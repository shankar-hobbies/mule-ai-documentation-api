import logging
import os

from langchain_core.messages import HumanMessage, SystemMessage

from graph.state import DocGenState
from llm.claude_client import get_llm, log_llm_usage
from services.doc_writer import save_markdown
from services.github_client import GitHubClient
from services.raml_resolver import RAMLResolver, ROOT_RAML_PATH

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a technical API documentation writer.
You will be given a fully resolved RAML 1.0 API specification.
Generate comprehensive, well-structured API documentation in Markdown format.

The documentation must include:
- API Overview (title, version, base URL, protocols, description)
- Authentication & Security Schemes (if defined)
- Global Headers (if any)
- All Endpoints grouped by resource path, each covering:
  - HTTP method and full path
  - Description
  - Request headers, query parameters, URI parameters
  - Request body with schema and example
  - Response codes with description, schema and example
- Data Types / Schemas section
- Traits and Resource Types (if used)
- Examples section (if defined separately)

Write in clear technical language suitable for developer API documentation.
Format cleanly for Markdown rendering.
Do not add any preamble or commentary outside the documentation itself."""


def fetch_raml_files(state: DocGenState) -> DocGenState:
    app_name = state["app_name"]
    branch = state["branch"]

    logger.info("[%s/%s] Fetching RAML files from GitHub", app_name, branch)

    client = GitHubClient(
        owner=os.environ["GITHUB_OWNER"],
        token=os.environ["GITHUB_TOKEN"],
    )
    resolver = RAMLResolver(client, repo=app_name, branch=branch)

    root_content = client.fetch_file(app_name, branch, ROOT_RAML_PATH)
    if root_content is None:
        return {
            **state,
            "raw_files": {},
            "error": f"Root RAML not found: {ROOT_RAML_PATH} in repo '{app_name}' on branch '{branch}'",
        }

    raw_files = resolver.fetch_all(root_path=ROOT_RAML_PATH)
    logger.info("[%s/%s] Fetched %d RAML file(s)", app_name, branch, len(raw_files))

    return {**state, "raw_files": raw_files, "error": None}


def resolve_raml(state: DocGenState) -> DocGenState:
    app_name = state["app_name"]
    branch = state["branch"]
    logger.info("[%s/%s] Resolving !include references", app_name, branch)

    client = GitHubClient(
        owner=os.environ["GITHUB_OWNER"],
        token=os.environ["GITHUB_TOKEN"],
    )
    resolver = RAMLResolver(client, repo=app_name, branch=branch)
    resolved = resolver.get_resolved_raml(state["raw_files"], root_path=ROOT_RAML_PATH)

    logger.info("[%s/%s] Resolved RAML length: %d chars", app_name, branch, len(resolved))
    return {**state, "resolved_raml": resolved}


def generate_documentation(state: DocGenState) -> DocGenState:
    app_name = state["app_name"]
    branch = state["branch"]
    logger.info("[%s/%s] Sending resolved RAML to LLM", app_name, branch)

    llm = get_llm()
    messages = [
        SystemMessage(content=SYSTEM_PROMPT),
        HumanMessage(content=state["resolved_raml"]),
    ]
    response = llm.invoke(messages)
    log_llm_usage(logger, response, f"raml_agent/{app_name}/{branch}")
    generated = response.content

    logger.info("[%s/%s] LLM response length: %d chars", app_name, branch, len(generated))
    return {**state, "generated_doc": generated}


def write_documentation(state: DocGenState) -> DocGenState:
    app_name = state["app_name"]
    branch = state["branch"]
    logger.info("[%s/%s] Writing documentation to disk", app_name, branch)

    output_file = save_markdown(app_name, branch, state["generated_doc"])
    return {**state, "output_file": output_file}
