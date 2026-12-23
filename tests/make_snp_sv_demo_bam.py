"""Write the synthetic SNP + SV Fiber-seq BAM (tests/variant_golden_builders.py write_snp_sv_bam: tests/sv_fixtures.py's
deletion and insertion with two SNPs added) to a fresh path, for the Variants › Genotype e2e spec.

usage: python tests/make_snp_sv_demo_bam.py <out.bam>
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from variant_golden_builders import write_snp_sv_bam  # noqa: E402


def main():
    out = Path(sys.argv[1])
    if out.exists():
        raise ValueError("Use a fresh test BAM path")
    write_snp_sv_bam(out)


if __name__ == "__main__":
    main()
