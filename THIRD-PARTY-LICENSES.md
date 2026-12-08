# Third-party content

The [MIT-0 license](LICENSE) covers the ChipAssist code, scripts, tests, samples and documentation in this repository.
It does not cover the third-party documentation in `kb-data/`, which is included as knowledge-base text and keeps its original license.
Each folder or archive below contains the original license file, with a `Source:` line pointing to where it was downloaded.

| Location in `kb-data/` | Project | License | License file |
|---|---|---|---|
| `klayout_docs_text/`, `archives/klayout_docs_text.zip` | [KLayout](https://github.com/KLayout/klayout) | GPL-3.0 | `LICENSE.txt` |
| `magic_docs_text/`, `archives/magic_docs_text.zip` | [Magic VLSI](https://github.com/RTimothyEdwards/magic) | BSD-style (Regents of the University of California) | `LICENSE.txt` |
| `netgen_docs_text/`, `archives/netgen_docs_text.zip` | [Netgen](https://github.com/RTimothyEdwards/netgen) | GPL-1.0 | `Copying.txt` |
| `openroad_docs_text/`, `archives/openroad_docs_text.zip` | [OpenROAD](https://github.com/The-OpenROAD-Project/OpenROAD) | BSD-3-Clause | `LICENSE.txt` |
| `archives/iverilog_docs_text.zip` | [Icarus Verilog](https://github.com/steveicarus/iverilog) | GPL-2.0 | `COPYING.txt` |
| `archives/opensta_docs_text.zip` | [OpenSTA](https://github.com/parallaxsw/OpenSTA) | GPL-3.0 | `LICENSE.txt` |
| `archives/sky130_docs_text.zip` | [SkyWater SKY130 PDK](https://github.com/google/skywater-pdk) | Apache-2.0 | `LICENSE.txt` |
| `archives/verilator_docs_text.zip` | [Verilator](https://github.com/verilator/verilator) | LGPL-3.0 or Artistic-2.0 | `LICENSE.txt` |
| `archives/yosys_docs_text.zip` | [Yosys](https://github.com/YosysHQ/yosys) | ISC | `COPYING.txt` |
| `archives/ngspice_docs_text.zip` | [ngspice User's Manual](https://ngspice.sourceforge.io/docs/ngspice-manual.pdf) | CC-BY-SA-4.0 (parts of chapters 12 and 25–29 public domain; chapter 30 New BSD) | `LICENSE.txt` |
| `sky130_rules/skywater-pdk__*` | [SkyWater SKY130 PDK](https://github.com/google/skywater-pdk) | Apache-2.0 | See `sky130_docs_text.zip` |
| `sky130_rules/open_pdks__*` | [open_pdks](https://github.com/RTimothyEdwards/open_pdks) | BSD-2-Clause (KLayout files) | `open_pdks__sky130__klayout__LICENSE.txt` |
| `openroad_flow_examples/sky130hd_*` | Design configs (`config.mk`, `constraint.sdc`, `rules-base.json`) from [OpenROAD-flow-scripts](https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts), plus reports and logs from running its gcd, ibex, aes and jpeg examples | BSD-3-Clause (ORFS); each example design keeps its own license | `ORFS_LICENSE.txt` |

`sky130_rules/SOURCES.json` lists the exact source URL and Git SHA for each SKY130 rule file.
`kb-data/README.md` and `kb-data/openroad_flow_examples/openroad-flow-wsl-setup-2024-12.md` are ChipAssist documentation and are covered by MIT-0.

Trademarks and product names belong to their owners.
