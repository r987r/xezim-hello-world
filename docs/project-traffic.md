# Selected project AXI traffic

The selected-project matrix in [project-compile.yml](../.github/workflows/project-compile.yml)
uses the catalog to generate and compile each supported design. Native CPU boot has its
own verdict. The default design uses the existing fabric regression. Other compiled
projects run [project_traffic.py](../tools/project_traffic.py) against their own
SuperNoC wrapper, AXI actors and monitor catalog.

For Project B the Ethernet DMA boundary writes to DDR and CPU SRAM. Both Ethernet
and PCIe host AXI agents then issue reads using ID 1 with DDR responses stalled.
The scoreboard checks response order and bytes at the selected sparse targets.
The passive trace must show the required transactions and responses for each actor.

The shared unloaded benchmark warms each permitted window, then measures
single-beat operations independently of the ordering test. Each permitted
operation requires a complete set of per-mesh AXI measurements. Router counts
describe topology. They cannot supply missing cycles.

The project-compile artifact includes the selected filelist, run plan and raw AXI
events under the traffic directory. The project-boot archive carries a compact
capture and receipt for Pages. The collector checks the run, attempt, project,
source and filelist identity and capture digest before rebuilding the views.
A historical result can be inspected without qualifying current-source timing.

These checks exercise FlooNoC RTL between AXI agents. Ethernet frames, PCIe TLPs,
the DDR controller and PHY still need separate integration tests.
