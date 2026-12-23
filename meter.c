#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

static int report(int fd, const char *data, size_t len)
{
    ssize_t n;
    do {
        n = send(fd, data, len, MSG_NOSIGNAL);
    } while (n < 0 && errno == EINTR);
    return n == (ssize_t)len ? 0 : -1;
}

static int startup_error(int fd, int err)
{
    char msg[64];
    int len = snprintf(msg, sizeof(msg), "E %d", err);
    report(fd, msg, (size_t)len);
    return 125;
}

static void child_error(int pipe_fd, int err)
{
    /* A single int fits in one atomic write to the blocking pipe. */
    while (write(pipe_fd, &err, sizeof(err)) < 0 && errno == EINTR) {}
    _exit(125);
}

/* Receive stdin/stdout after bwrap starts, so its monitor never owns them. */
static int receive_pipes(int fd)
{
    int pipes[2];
    union {
        struct cmsghdr align;
        char bytes[CMSG_SPACE(sizeof(pipes))];
    } control;
    char tag;
    struct iovec iov = {&tag, 1};
    struct msghdr msg = {
        .msg_iov = &iov, .msg_iovlen = 1,
        .msg_control = control.bytes, .msg_controllen = sizeof(control.bytes)
    };
    ssize_t n;
    do {
        n = recvmsg(fd, &msg, MSG_CMSG_CLOEXEC | MSG_DONTWAIT);
    } while (n < 0 && errno == EINTR);
    if (n < 0) return -1;
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    if (n != 1 || tag != 'P' || (msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) ||
        !c || c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS ||
        c->cmsg_len != CMSG_LEN(sizeof(pipes))) {
        errno = EINVAL;
        return -1;
    }
    memcpy(pipes, CMSG_DATA(c), sizeof(pipes));
    if (dup2(pipes[0], STDIN_FILENO) < 0 || dup2(pipes[1], STDOUT_FILENO) < 0) return -1;
    close(pipes[0]);
    close(pipes[1]);
    return 0;
}

int main(int argc, char *argv[])
{
    if (argc < 3) return 125;
    int private_stdio = !strcmp(argv[1], "--pipes");
    if (private_stdio) {
        if (argc < 4) return 125;
        ++argv;
    }
    char *end;
    errno = 0;
    long value = strtol(argv[1], &end, 10);
    if (errno || end == argv[1] || *end || value < 3 || value > INT_MAX) return 125;
    int fd = (int)value;

    if (prctl(PR_SET_DUMPABLE, 0, 0L, 0L, 0L) < 0) return startup_error(fd, errno);
    if (private_stdio && receive_pipes(fd) < 0) return startup_error(fd, errno);
    struct sigaction sa = {.sa_handler = SIG_DFL};
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGCHLD, &sa, NULL) < 0) return startup_error(fd, errno);

    int errors[2];
    if (pipe2(errors, O_CLOEXEC) < 0) return startup_error(fd, errno);
    pid_t child = fork();
    if (child < 0) return startup_error(fd, errno);
    if (child == 0) {
        close(errors[0]);
        if (report(fd, "S", 1) < 0) child_error(errors[1], errno);
        close(fd);
        execvp(argv[2], argv + 2);
        child_error(errors[1], errno);
    }

    close(errors[1]);
    /* Only the program should hold the pipes open during an interaction. */
    close(STDIN_FILENO);
    close(STDOUT_FILENO);
    close(STDERR_FILENO);
    int status;
    struct rusage usage;
    pid_t finished;
    do {
        finished = wait4(child, &status, 0, &usage);
    } while (finished < 0 && errno == EINTR);
    if (finished < 0) return startup_error(fd, errno);

    /* EOF means exec succeeded. A real contestant can itself exit with 125. */
    int err;
    ssize_t n;
    do {
        n = read(errors[0], &err, sizeof(err));
    } while (n < 0 && errno == EINTR);
    if (n < 0) return startup_error(fd, errno);
    if (n > 0) return startup_error(fd, n == (ssize_t)sizeof(err) ? err : EIO);
    close(errors[0]);

    char msg[64];
    int len = snprintf(msg, sizeof(msg), "R %ld", usage.ru_maxrss);
    if (report(fd, msg, (size_t)len) < 0) return 125;
    close(fd);

    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) {
        int sig = WTERMSIG(status);
        sigset_t set;
        sigemptyset(&set);
        sigaddset(&set, sig);
        sigaction(sig, &sa, NULL);
        sigprocmask(SIG_UNBLOCK, &set, NULL);
        kill(getpid(), sig);
        return 128 + sig;
    }
    return 125;
}
