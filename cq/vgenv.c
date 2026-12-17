/* cq: setenv, putenv and clearenv that never call libc's, LD_PRELOADed into daemons run under valgrind when a
 * vstart test sets valgrind_env_shim: true.
 *
 * Why: on some hosts a tracing agent puts uprobes on libc's environment functions, so their first byte is an int3.
 * Natively the kernel handles the probe; valgrind translates the code itself and executes the int3 as a real
 * SIGTRAP, so any daemon that calls setenv (tcmalloc does, in MallocExtension::Initialize at library init) dies at
 * start. Interposing these symbols keeps libc's copies from being called at all.
 *
 * Strings and environ arrays live in mmap'd memory, not malloc's, so memcheck sees no leak from them. unsetenv and
 * getenv stay libc's: they only read or shift environ in place. */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/types.h>

extern char **environ;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static char *arena;
static size_t used, cap;

static void *amalloc(size_t n)
{
  n = (n + 15) & ~(size_t)15;
  if (!arena || used + n > cap) {
    size_t c = n > (1 << 20) ? n : (1 << 20);
    void *p = mmap(NULL, c, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED)
      return NULL;
    arena = p;
    cap = c;
    used = 0;
  }
  void *p = arena + used;
  used += n;
  return p;
}

static ssize_t find(const char *name, size_t nlen)
{
  for (size_t i = 0; environ && environ[i]; i++)
    if (!strncmp(environ[i], name, nlen) && environ[i][nlen] == '=')
      return i;
  return -1;
}

/* kv is "name=value"; the caller holds the lock */
static int put(char *kv, size_t nlen)
{
  ssize_t i = find(kv, nlen);
  if (i >= 0) {
    environ[i] = kv;
    return 0;
  }
  size_t n = 0;
  while (environ && environ[n])
    n++;
  char **ne = amalloc((n + 2) * sizeof(char *));
  if (!ne) {
    errno = ENOMEM;
    return -1;
  }
  if (n)
    memcpy(ne, environ, n * sizeof(char *));
  ne[n] = kv;
  ne[n + 1] = NULL;
  environ = ne;
  return 0;
}

int setenv(const char *name, const char *value, int overwrite)
{
  if (!name || !*name || strchr(name, '=')) {
    errno = EINVAL;
    return -1;
  }
  size_t nl = strlen(name), vl = strlen(value);
  int r = 0;
  pthread_mutex_lock(&lock);
  if (overwrite || find(name, nl) < 0) {
    char *kv = amalloc(nl + vl + 2);
    if (!kv) {
      errno = ENOMEM;
      r = -1;
    } else {
      memcpy(kv, name, nl);
      kv[nl] = '=';
      memcpy(kv + nl + 1, value, vl + 1);
      r = put(kv, nl);
    }
  }
  pthread_mutex_unlock(&lock);
  return r;
}

int putenv(char *s)
{
  char *eq = strchr(s, '=');
  if (!eq)
    return unsetenv(s);
  pthread_mutex_lock(&lock);
  int r = put(s, eq - s);
  pthread_mutex_unlock(&lock);
  return r;
}

int clearenv(void)
{
  pthread_mutex_lock(&lock);
  environ = NULL;
  pthread_mutex_unlock(&lock);
  return 0;
}
