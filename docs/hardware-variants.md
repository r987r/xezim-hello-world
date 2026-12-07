# Test-independent SoC hardware variant identities (#165)

The existing regression source YAML defines tests; it is not itself a hardware
variant directory. Run:

    python3 tools/hardware_variants.py --out .tools/variants/catalog.json

This derives project/variant names using the existing canonical
`test_identity.config_target` algorithm. Two directed/randomized tests may
share one build; hardware is not redefined just because a scenario changes.
Uncompiled variants are explicitly `declared_only_not_compiled`.

After preparing real source filelists with `regress.py --stage files`, run

    # Set workspace to the parent of sources.f from the exact combined FILES output.
    python3 tools/hardware_variants.py --out .tools/variants/verified.json \
      --require-resolved --files-workspace "$workspace"

to verify every source/identity/archive hash and check that two tests claiming
one hardware variant actually select the same RTL `soc_top.sv` SHA. Missing,
tampered or conflicting sources fail closed. This verifies selected source
identity; RTL elaboration, correct bytes and accepted traffic require their
own evidence.

Generator-owned review RTL is checked in for the
[default](../gen/projects/xezim_soc_dv/variants/default/rtl/soc_top.sv) and
[combined Ethernet/DDR/PCIe](../gen/projects/xezim_soc_dv/variants/ethernet-ddr-pcie/rtl/soc_top.sv)
variants. Use `make check-generated` for the default tree and
`make check-generated-combined` for the combined tree's exact selected-source
and portable-filelist replay. Run-specific source review copies remain in
`.tools/`.

The combined build is authored in
[`config/hardware-builds.yaml`](../config/hardware-builds.yaml), independently
of the regression profile. Use
`python3 tools/generate_hardware.py --build ethernet-ddr-pcie` to generate its
312 compiler inputs without dispatching a test. The runner and generated
variant publisher consume the same source policy and composition driver;
compatibility checks reject a regression selection that differs from the
named hardware build. See the [build and comparison commands](build-hardware-variant.md).
Selected semantic and bit-level qualification still requires its own evidence
under [#184](https://github.com/r987r/xezim-hello-world/issues/184).
