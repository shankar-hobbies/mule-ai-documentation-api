from langgraph.graph import END, StateGraph

from graph.nodes import (
    fetch_raml_files,
    generate_documentation,
    resolve_raml,
    write_documentation,
)
from graph.state import DocGenState


def _route_after_fetch(state: DocGenState) -> str:
    return END if state.get("error") else "resolve_raml"


def build_graph() -> StateGraph:
    graph = StateGraph(DocGenState)

    graph.add_node("fetch_raml_files", fetch_raml_files)
    graph.add_node("resolve_raml", resolve_raml)
    graph.add_node("generate_documentation", generate_documentation)
    graph.add_node("write_documentation", write_documentation)

    graph.set_entry_point("fetch_raml_files")
    graph.add_conditional_edges("fetch_raml_files", _route_after_fetch)
    graph.add_edge("resolve_raml", "generate_documentation")
    graph.add_edge("generate_documentation", "write_documentation")
    graph.add_edge("write_documentation", END)

    return graph.compile()


doc_gen_graph = build_graph()
