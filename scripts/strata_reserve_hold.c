/* strata_reserve_hold — a VRAM placeholder for Strata's extra cards.
 *
 * Strata's --vram-reserve-mib is one number for every card, and the engine
 * sizes its expert cache from the VRAM that is actually FREE at load time
 * ("the VRAM reserve was lowered so the expert cache fits"). So to keep MORE
 * free on one card than another, hold that extra memory with this process
 * before the engine starts: the engine sees less free and shrinks around it.
 *
 *   usage: strata_reserve_hold "idx:MiB[,idx:MiB...]"
 *          e.g. "1:1024" keeps 1024 MiB claimed on device index 1 forever.
 *
 * Device indexes follow HIP's enumeration order, same as the engine's CUDA0,
 * CUDA1... Allocate failure is fatal — better a loud crash at start than a
 * silently unheld reserve.  (LLM-Manager, 0.5.473; see loaders/strata.py.)
 */
#include <hip/hip_runtime.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s \"idx:MiB[,idx:MiB...]\"\n", argv[0]); return 2; }
    void *hold[8];
    int n = 0;
    char buf[512];
    strncpy(buf, argv[1], sizeof(buf) - 1);
    buf[sizeof(buf) - 1] = 0;
    for (char *save = buf, *tok; n < 8 && (tok = strsep(&save, ",")) != NULL; ) {
        if (!*tok) continue;
        char *colon = strchr(tok, ':');
        if (!colon) { fprintf(stderr, "hold: bad pair '%s' (want idx:MiB)\n", tok); return 2; }
        *colon = 0;
        int idx = atoi(tok);
        unsigned long long mib = strtoull(colon + 1, NULL, 10);
        if (idx < 0 || idx >= 16 || mib == 0) { fprintf(stderr, "hold: bad pair '%s'\n", tok); return 2; }
        if (hipSetDevice(idx) != hipSuccess) { fprintf(stderr, "hold: no device %d\n", idx); return 1; }
        if (hipMalloc(&hold[n], mib * 1048576ULL) != hipSuccess) {
            fprintf(stderr, "hold: could not claim %llu MiB on device %d\n", mib, idx);
            return 1;
        }
        fprintf(stderr, "hold: %llu MiB claimed on device %d\n", mib, idx);
        n++;
    }
    fflush(stdout); fflush(stderr);
    for (;;) sleep(3600);   /* the container's lifetime is ours; SIGTERM kills us */
    return 0;
}
