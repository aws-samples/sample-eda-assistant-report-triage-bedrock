# FAQ: Running OpenROAD-flow-scripts on Windows (WSL2) — tested setup, December 2024 tool versions

*Team note, tested on 2 December 2026 on a Windows 11 laptop. This describes one tested combination of tool versions, not the current upstream recommendation. For current instructions see the official ORFS guides in `design-methods/openroad-flow/user/` (BuildWithWSL.md, BuildWithPrebuilt.md, BuildWithDocker.md).*

## Can OpenROAD run on Windows?

Not natively. OpenROAD publishes Linux builds only. On Windows, run it inside Linux: WSL2 with Ubuntu, Docker, or a Linux EC2 instance. With WSL2 on Windows 11, the OpenROAD and KLayout GUIs display on the Windows desktop through WSLg.

## Which tool versions work together?

ORFS expects tool versions that match its own commit. The newest prebuilt OpenROAD packages are on the Precision Innovations VaultLink portal; the last one published on GitHub is from 2024-12-14. This combination was tested end to end:

| Tool | Version | Install location | How it was installed |
|---|---|---|---|
| Ubuntu | 22.04.5 LTS under WSL2 | WSL distro `Ubuntu-22.04` | `wsl --install -d Ubuntu-22.04` |
| OpenROAD | v2.0-17598-ga008522d8 (2024-12-14) | `/usr/bin/openroad` | Precision Innovations GitHub release `openroad_2.0-17598-ga008522d8_amd64-ubuntu-22.04.deb`, installed with `apt install ./<file>.deb` |
| OpenROAD-flow-scripts | commit 8ae3ae3 (2024-12-13), the last commit before the OpenROAD build date | `~/OpenROAD-flow-scripts` | `git clone`, then `git checkout $(git rev-list -1 --before="2024-12-15" origin/master)` |
| Yosys | 0.48 (the version that ORFS commit pins) | `~/orfs-tools/bin/yosys` | Built from the ORFS `tools/yosys` submodule: `make -j$(nproc) PREFIX=~/orfs-tools CONFIG=gcc && make install` |
| KLayout | 0.29.12 | `/usr/bin/klayout` | Official Ubuntu 22.04 package from klayout.org |
| SKY130 HD platform | included with ORFS | `~/OpenROAD-flow-scripts/flow/platforms/sky130hd` | — |

The ORFS commit pins OpenROAD commit 676f845, while the prebuilt package is a008522 from the same week. The sky130hd gcd flow ran cleanly with this small mismatch.

Ubuntu's own `apt install yosys` package is far too old for ORFS; build Yosys from the ORFS submodule or use OSS CAD Suite.

## How do I point ORFS at these tools?

Create `~/orfs_env.sh` and source it in every new shell:

```bash
export FLOW_HOME=~/OpenROAD-flow-scripts/flow
export OPENROAD_EXE=/usr/bin/openroad
export YOSYS_EXE=~/orfs-tools/bin/yosys
export KLAYOUT_CMD=$(command -v klayout)
export PATH=~/orfs-tools/bin:$PATH
```

## How do I run the gcd sample design on SKY130?

```bash
source ~/orfs_env.sh
cd $FLOW_HOME
make DESIGN_CONFIG=./designs/sky130hd/gcd/config.mk EQUIVALENCE_CHECK=0   # full RTL-to-GDS flow
make DESIGN_CONFIG=./designs/sky130hd/gcd/config.mk gui_final             # open the final layout in the OpenROAD GUI
make DESIGN_CONFIG=./designs/sky130hd/gcd/config.mk clean_all             # remove results and start over
```

The full flow takes about one minute on a 12-core laptop. Final outputs (`6_final.gds`, `.def`, `.odb`, `.v`, `.sdc`, `.spef`) are in `results/sky130hd/gcd/base/`, reports in `reports/sky130hd/gcd/base/`, and logs in `logs/sky130hd/gcd/base/`.

## Why does CTS fail with `couldn't execute "eqy": no such file or directory`?

The sky130hd gcd design sets `EQUIVALENCE_CHECK ?= 1` in its `config.mk`. After clock tree synthesis, `scripts/cts.tcl` runs a formal equivalence check with `eqy` (Yosys EQY, the equivalence checking front end). If `eqy` is not installed, the CTS stage stops with:

```
Error: cts.tcl, 86 couldn't execute "eqy": no such file or directory
```

Fixes:

- Skip the check: add `EQUIVALENCE_CHECK=0` to the `make` command (as above). The flow continues from where it stopped.
- Or install `eqy` (for example from OSS CAD Suite) and make sure it is on `PATH`, then rerun `make` with the check enabled.

## What results should gcd on sky130hd give?

With a 2.5 ns clock, the tested run gave:

| Metric | Result | ORFS limit (`rules-base.json`) |
|---|---|---|
| Setup worst slack (WNS) | −0.47 ns | ≥ −0.96 ns |
| Setup total negative slack (TNS) | −3.89 ns | not set |
| Cell area | 3,906 µm² (485 cells) | ≤ 5,256 µm² |
| Route DRC errors (detailed route) | 0 (215 → 75 → 173 → 1 → 0 over the iterations) | 0 |
| Total power | 2.63 mW | not set |

Negative WNS within the ORFS limit is expected for this design at 2.5 ns; ORFS's own CI accepts it. The text reports from this run are in `design-methods/openroad-flow/examples/sky130hd_gcd/`.

## What results do ibex, aes and jpeg give on sky130hd?

The larger sample designs run unchanged with the same tools and command (replace `gcd` with the design name, keep `EQUIVALENCE_CHECK=0`). Tested runs on the same 12-core laptop, one design at a time:

| Design | What it is | Clock | Run time | Setup WNS (ORFS limit) | Setup TNS | Cell area, µm² (ORFS limit) | Cells | Power | Route DRC |
|---|---|---|---|---|---|---|---|---|---|
| ibex | RISC-V CPU core (`ibex_core`) | 10 ns | 56 min | −1.46 ns (≥ −1.96) | −202 ns | 184,394 (≤ 205,228) | 20,278 | 145 mW | 0 |
| aes | AES cipher (`aes_cipher_top`) | 4.5 ns | 30 min | −0.20 ns (≥ −0.31) | −0.90 ns | 118,057 (≤ 135,766) | 18,080 | 391 mW | 0 |
| jpeg | JPEG encoder (`jpeg_encoder`) | 8 ns | 33 min | +0.30 ns (≥ −0.09) | 0 ns | 535,562 (≤ 615,298) | 57,913 | 653 mW | 0 |

All three pass their ORFS `rules-base.json` limits and produce a final GDS. How they differ as examples:

- **ibex** has many violating setup paths (−202 ns TNS) while still inside its limit; it is the best example for reading timing reports and timing repair.
- **aes** ends with a few small setup violations (−0.20 ns WNS).
- **jpeg** meets timing with positive slack; it is a clean reference.
- **Run time** is dominated by CTS timing repair (ibex) and detailed routing (all three).
- **Detailed routing converges to 0 DRC violations in passes.** The first pass starts with tens of thousands of violations and reaches 0: ibex 20,061 → 0 in 16 iterations, aes 16,471 → 0 in 10, jpeg 19,820 → 0 in 6. After antenna repair the router runs one or two more, shorter passes, each starting from a few hundred to a few thousand violations and again ending at 0. In total: ibex 3 passes (20,061 → 0, then 3,558 → 0, then 386 → 0), aes 2 passes (16,471 → 0, then 499 → 0), jpeg 3 passes (19,820 → 0, then 1,467 → 0, then 179 → 0). Seeing violations jump back up at the start of a later pass is normal.
- **Peak memory** in detailed routing was 3.2 GB (ibex), 4.9 GB (aes) and 4.2 GB (jpeg).

The text reports are in `design-methods/openroad-flow/examples/sky130hd_ibex/`, `sky130hd_aes/` and `sky130hd_jpeg/`: synthesis statistics, post-CTS and final timing reports, the final report log, the detailed routing log, and each design's `config.mk`, `constraint.sdc` and `rules-base.json`.

## Other gotchas

- Run the flow from the Linux file system (`~/...`), not from `/mnt/c/...`; Windows drives are much slower from WSL.
- Docker Desktop needs a paid subscription for large companies. Docker Engine inside the WSL2 distro avoids that.
- Larger sample designs take much longer and need more memory: 30–56 minutes and 3–5 GB peak memory for ibex, aes and jpeg (see the table above), versus about one minute for gcd.
