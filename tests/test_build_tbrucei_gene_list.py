from tools.tbrucei.build_gene_list import build_gene_rows, parse_ncbi_feature_table


FEATURE_TABLE = """\
# feature\tclass\tassembly\tassembly_unit\tseq_type\tchromosome\tgenomic_accession\tstart\tend\tstrand\tproduct_accession\tnon-redundant_refseq\trelated_accession\tname\tsymbol\tGeneID\tlocus_tag\tfeature_interval_length\tproduct_length\tattributes
gene\tprotein_coding\tGCF\tPrimary Assembly\tchromosome\t1\tNC_1\t1\t10\t-\t\t\t\t\t\t1\tTB927.1.100\t10\t\tpartial;old_locus_tag=Tb927.1.100
gene\tprotein_coding\tGCF\tPrimary Assembly\tchromosome\t1\tNC_1\t20\t30\t+\t\t\t\t\tPGKC\t2\tTB927.1.700\t10\t\told_locus_tag=Tb927.1.700
gene\tsnoRNA\tGCF\tPrimary Assembly\tchromosome\t1\tNC_1\t40\t50\t+\t\t\t\t\t\t3\tTB927.1.900\t10\t\told_locus_tag=Tb927.1.900
gene\tprotein_coding\tGCF\tPrimary Assembly\tchromosome\t9\tNC_9\t1\t10\t+\t\t\t\t\t\t4\tTb09.354.0020\t10\t\t
"""

UNIPROT = """\
Entry\tGene Names
Q1\tREL1 Tb927.1.100
Q2\tTb927.1.900
"""


def test_parse_normalizes_tb927_loci():
    genes = parse_ncbi_feature_table(FEATURE_TABLE)
    assert [gene["locus"] for gene in genes] == [
        "Tb927.1.100",
        "Tb927.1.700",
        "Tb927.1.900",
        "Tb09.354.0020",
    ]
    assert genes[1]["name"] == "PGKC"


def test_uniprot_fills_missing_names_only():
    rows, named = build_gene_rows(FEATURE_TABLE, UNIPROT, include_all_genes=True)
    by_locus = {row["locus"]: row["name"] for row in rows}
    assert by_locus["Tb927.1.100"] == "REL1"
    assert by_locus["Tb927.1.700"] == "PGKC"
    assert by_locus["Tb927.1.900"] == ""
    assert named == 2


def test_protein_filter_drops_rna():
    rows, _named = build_gene_rows(FEATURE_TABLE, UNIPROT, include_all_genes=False)
    assert [row["locus"] for row in rows] == [
        "Tb927.1.100",
        "Tb927.1.700",
        "Tb09.354.0020",
    ]
