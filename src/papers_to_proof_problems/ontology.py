"""One mathematical paper ontology; no domain routing or legacy task aliases."""

from dataclasses import dataclass

STRUCTURAL = [
    {
        "desc": "High-level summary — what is the paper about, what is the main "
        "result, why does it matter",
        "name": "overview",
    },
    {
        "desc": "Why this problem matters, prior work, what gap is being filled",
        "name": "motivation",
    },
    {
        "desc": "Interpretation of results, limitations, open questions, future work",
        "name": "discussion",
    },
    {
        "desc": "An aside or commentary that clarifies but isn't logically necessary",
        "name": "remark",
    },
]

LOGICAL = [
    {"desc": "A formal definition introduced or recalled", "name": "definition"},
    {
        "desc": "Something taken as given (e.g. P != NP, model/setup assumption)",
        "name": "assumption",
    },
    {"desc": "An informal or semi-formal assertion the paper makes", "name": "claim"},
    {"desc": "A formally stated theorem proved in the paper", "name": "theorem"},
    {"desc": "A formally stated lemma proved in the paper", "name": "lemma"},
    {"desc": "A formally stated proposition proved in the paper", "name": "proposition"},
    {"desc": "A direct consequence of another result", "name": "corollary"},
    {"desc": "A statement the paper conjectures but does not prove", "name": "conjecture"},
    {
        "desc": "A named proof method (e.g. probabilistic method, reduction from 3SAT)",
        "name": "proof_technique",
    },
    {
        "desc": "A concrete instance illustrating a definition or showing a bound is tight",
        "name": "example",
    },
    {
        "desc": "An explicit mathematical construction (e.g. a specific graph, code, adversary)",
        "name": "construction",
    },
]

RELATIONS = [
    {"desc": "Child logically requires parent", "name": "depends_on"},
    {"desc": "Child makes parent more concrete", "name": "elaborates"},
    {"desc": "Child establishes parent", "name": "proves"},
    {"desc": "Child motivates parent", "name": "motivates"},
    {"desc": "Child is specific instance of parent", "name": "instantiates"},
    {"desc": "Child is more general version", "name": "generalizes"},
    {"desc": "Child references external result", "name": "cites"},
]


@dataclass(frozen=True)
class MathOntology:
    persona: str = "expert reader of research mathematics and theoretical computer science papers"
    paper_descriptor: str = "research mathematics paper"

    def all_node_types(self):
        return [t["name"] for t in STRUCTURAL + LOGICAL]

    def all_edge_relations(self):
        return [r["name"] for r in RELATIONS]

    def enrichable_types(self):
        return {"theorem", "lemma", "proposition", "corollary", "claim", "conjecture"}

    def node_type_docs(self):
        return "\n".join(f"- `{t['name']}`: {t['desc']}" for t in STRUCTURAL + LOGICAL)

    def edge_relation_docs(self):
        return "\n".join(f"- `{r['name']}`: {r['desc']}" for r in RELATIONS)

    def enrichable_types_str(self):
        return ", ".join(sorted(self.enrichable_types()))


def current_domain() -> MathOntology:
    return MathOntology()
