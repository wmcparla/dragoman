#pragma once
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>
// The test's own network
#define socket(...) net_socket(__VA_ARGS__)
#define connect(...) net_connect(__VA_ARGS__)
#define send(...) net_send(__VA_ARGS__)
#define recv(...) net_recv(__VA_ARGS__)
#define close(...) net_close(__VA_ARGS__)
#define setsockopt(...) net_setsockopt(__VA_ARGS__)
#define shutdown(...) net_shutdown(__VA_ARGS__)
int net_socket(int family, int type, int protocol);
int net_connect(int s, const struct sockaddr *to, socklen_t size);
ssize_t net_send(int s, const void *b, size_t n, int flags);
ssize_t net_recv(int s, void *b, size_t n, int flags);
int net_close(int s);
int net_setsockopt(int s, int level, int option, const void *value, socklen_t size);
int net_shutdown(int s, int how);
