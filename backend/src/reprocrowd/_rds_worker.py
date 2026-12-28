"""Set a Linux address space limit before entering the RDS sandbox."""
import os
import sys

# R needs room for native libraries and allocations outside its vector heap.
ADDRESS_BYTES = 2 * 1024**3
VECTOR_BYTES = 1024**3


def limit_command(argv: list[str]) -> list[str]:
    if not sys.platform.startswith("linux"):
        return argv
    # A separate interpreter avoids preexec_fn in the multithreaded service.
    return [sys.executable, "-I", "-m", "reprocrowd._rds_worker", *argv]


if __name__ == "__main__":
    import resource

    inherited = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([ADDRESS_BYTES] + [n for n in inherited if n != resource.RLIM_INFINITY])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    os.execv(sys.argv[1], sys.argv[1:])
