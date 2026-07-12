import logging

from app.validation import generated_doc_path

logger = logging.getLogger(__name__)


def save_markdown(app_name: str, branch: str, content: str) -> str:
    file_path = generated_doc_path(app_name, branch, "api-doc")
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    logger.info("Documentation written to %s", file_path)
    return str(file_path)
