// Nonblocking primitives for the Blood event loop. All returned descriptors
// are close-on-exec. Negative descriptors mean failure.
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/sendfile.h>
#endif

extern char **environ;
static volatile sig_atomic_t stopped;
static volatile sig_atomic_t wake_fd = -1;
static int prepare(int fd);
// A child can close both pipes before its exit status is available. Wake
// poll even if SIGCHLD arrived between the last waitid and the next poll.
static void wake(int sig) {
  (void)sig;
  int saved = errno;
  if (wake_fd >= 0)
    (void)write(wake_fd, "x", 1);
  errno = saved;
}
static void stop(int sig) {
  stopped = 1;
  wake(sig);
}
int ix_stopped(void) { return stopped; }
int ix_init(void) {
  umask(0077);
  int fds[2];
  if (pipe(fds) || prepare(fds[0]) < 0 || prepare(fds[1]) < 0)
    return -1;
  wake_fd = fds[1];
  signal(SIGPIPE, SIG_IGN);
  signal(SIGCHLD, wake);
  signal(SIGINT, stop);
  signal(SIGTERM, stop);
  return fds[0];
}
static int prepare(int fd) {
  if (fd < 0)
    return -1;
  if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 ||
      fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
    close(fd);
    return -1;
  }
  return fd;
}
int ix_listen(const char *host, size_t n, uint16_t port) {
  char service[8];
  snprintf(service, sizeof service, "%u", port);
  char *node = strndup(host, n);
  struct addrinfo hints = {.ai_socktype = SOCK_STREAM, .ai_family = AF_UNSPEC},
                  *list;
  if (!node)
    return -1;
  int err = getaddrinfo(node, service, &hints, &list);
  free(node);
  if (err)
    return -1;
  int fd = -1, one = 1;
  for (struct addrinfo *p = list; p; p = p->ai_next) {
    fd = prepare(socket(p->ai_family, p->ai_socktype, p->ai_protocol));
    if (fd < 0)
      continue;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    // Accepted sockets inherit this. A small sendfile after the headers
    // would otherwise wait for a delayed ACK on a persistent connection.
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (!bind(fd, p->ai_addr, p->ai_addrlen) && !listen(fd, 128))
      break;
    close(fd);
    fd = -1;
  }
  freeaddrinfo(list);
  return fd;
}
int ix_accept(int fd) { return prepare(accept(fd, NULL, NULL)); }
void ix_close(int fd) {
  if (fd >= 0)
    close(fd);
}
void ix_poll(struct pollfd *set, size_t count, int ms) { poll(set, count, ms); }
static int64_t result(ssize_t n) {
  if (n > 0)
    return n;
  if (n < 0 && (errno == EAGAIN || errno == EINTR))
    return 0;
  return -1;
}
int64_t ix_read(int fd, void *buf, size_t len) {
  return result(read(fd, buf, len));
}
int64_t ix_write(int fd, const void *buf, size_t len) {
  return result(write(fd, buf, len));
}
int ix_file(const char *path, size_t n) {
  char *p = strndup(path, n);
  if (!p)
    return -1;
  int fd = open(p, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
  free(p);
  struct stat s;
  if (fd >= 0 && (fstat(fd, &s) || !S_ISREG(s.st_mode))) {
    close(fd);
    return -1;
  }
  return fd;
}
int64_t ix_sendfile(int socket_fd, int file, uint64_t start, uint64_t len) {
  off_t offset = start;
  if (len > 1048576)
    len = 1048576;
#ifdef __APPLE__
  off_t amount = len;
  int rc = sendfile(file, socket_fd, offset, &amount, NULL, 0);
  return result(amount > 0 ? amount : rc);
#else
  return result(sendfile(socket_fd, file, &offset, len));
#endif
}
int ix_lock(const char *path, size_t n, int create) {
  char *p = strndup(path, n);
  if (!p)
    return -1;
  int fd = open(p,
                O_WRONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC |
                    (create ? O_CREAT : 0),
                0600);
  free(p);
  struct stat s;
  if (fd >= 0 &&
      (fstat(fd, &s) || !S_ISREG(s.st_mode) || flock(fd, LOCK_EX | LOCK_NB))) {
    close(fd);
    return -1;
  }
  return fd;
}
int ix_private(const char *path, size_t n, int fix) {
  char *p = strndup(path, n);
  if (!p)
    return 0;
  int fd = open(p, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
  free(p);
  if (fd < 0)
    return 0;
  struct stat s;
  int ok = !fstat(fd, &s) && s.st_uid == geteuid() &&
           (!(s.st_mode & 0077) || (fix && !fchmod(fd, 0700)));
  close(fd);
  return ok;
}
int64_t ix_space(const char *path, size_t n) {
  struct statvfs s;
  char *p = strndup(path, n);
  if (!p)
    return -1;
  int ok = !statvfs(p, &s);
  free(p);
  return ok ? (int64_t)(s.f_bavail * s.f_frsize) : -1;
}

struct child {
  int pid, out, err;
};
// Each argument has a terminating NUL. No shell is involved.
struct child ix_spawn(const char *block, size_t n) {
  struct child failed = {-1, -1, -1};
  char *argv[96];
  size_t i = 0;
  if (!n || block[n - 1] != 0)
    return failed;
  for (size_t at = 0; at < n; at += strlen(block + at) + 1) {
    if (i == 95)
      return failed;
    argv[i++] = (char *)block + at;
  }
  argv[i] = NULL;
  int out[2], err[2];
  if (pipe(out))
    return failed;
  if (pipe(err)) {
    close(out[0]);
    close(out[1]);
    return failed;
  }
  out[0] = prepare(out[0]);
  err[0] = prepare(err[0]);
  posix_spawn_file_actions_t actions;
  posix_spawnattr_t attr;
  if (out[0] < 0 || err[0] < 0 || posix_spawn_file_actions_init(&actions))
    goto fail;
  if (posix_spawnattr_init(&attr)) {
    posix_spawn_file_actions_destroy(&actions);
    goto fail;
  }
  pid_t pid;
  sigset_t defaults;
  sigemptyset(&defaults);
  sigaddset(&defaults, SIGPIPE);
  int rc =
      posix_spawnattr_setflags(&attr,
                               POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF) ||
      posix_spawnattr_setsigdefault(&attr, &defaults) ||
      posix_spawnattr_setpgroup(&attr, 0) ||
      posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0) ||
      posix_spawn_file_actions_adddup2(&actions, out[1], 1) ||
      posix_spawn_file_actions_adddup2(&actions, err[1], 2) ||
      posix_spawn_file_actions_addclose(&actions, out[1]) ||
      posix_spawn_file_actions_addclose(&actions, err[1]) ||
      posix_spawnp(&pid, argv[0], &actions, &attr, argv, environ);
  posix_spawn_file_actions_destroy(&actions);
  posix_spawnattr_destroy(&attr);
  if (rc)
    goto fail;
  close(out[1]);
  close(err[1]);
  return (struct child){pid, out[0], err[0]};
fail:
  ix_close(out[0]);
  ix_close(err[0]);
  close(out[1]);
  close(err[1]);
  return failed;
}
int ix_wait(int pid, int cancel) {
  int status;
  if (pid <= 0)
    return 127;
  if (!cancel) {
    // Keep the leader's PID reserved while disposing of any descendants
    // still holding pipes or writing into the scratch directory.
    siginfo_t info = {0};
    if (waitid(P_PID, pid, &info, WNOHANG | WNOWAIT | WEXITED) < 0)
      return errno == EINTR ? -1 : 127;
    if (!info.si_pid)
      return -1;
  }
  kill(-pid, SIGKILL);
  pid_t rc;
  do {
    rc = waitpid(pid, &status, 0);
  } while (rc == -1 && errno == EINTR);
  return rc > 0 && WIFEXITED(status) ? WEXITSTATUS(status) : 127;
}
