# ALL queries via serena (owner directive 2026-12-09, strengthening serena-first)

Every query — not just code analysis — enters through serena first: serena's
memory is consulted for prior findings, the routing table picks the lane, and
results write back into serena memory. No direct-to-tool probing that skips
the memory read/write loop. This is what makes the system compound: each query
leaves the estate's knowledge richer for the next one.
