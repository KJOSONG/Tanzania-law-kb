"""项目配置加载模块（严禁读取或打印任何凭据 JSON 明文）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "tanzania_law.db"
DEFAULT_CACHE_DIR = PROJECT_ROOT / "cache"
DEFAULT_MODEL_DIR = PROJECT_ROOT / "models" / "bge-m3-onnx"
DEFAULT_SKILL_KB_PATH = PROJECT_ROOT / "skill" / "references" / "坦桑尼亚法规知识库.md"

ALLOWED_GEMINI_BATCH_MODEL = "gemini-3.8-flash"
DEFAULT_LOCAL_EMBED_MODEL = "BAAI/bge-m3"


def _load_dotenv_if_present(env_path: Path) -> None:
    """轻量读取 .env 文件到 os.environ（仅填充未设置的变量）。"""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    """运行期配置（仅保存路径与非敏感参数）。"""

    project_root: Path
    db_path: Path
    cache_dir: Path
    onnx_model_dir: Path
    skill_kb_path: Path
    gcp_project_id: str
    gcp_location: str
    credentials_path: Path | None
    docai_location: str
    docai_processor_id: str
    gcs_batch_bucket: str
    gemini_batch_model: str
    gemini_embedding_model: str

    @classmethod
    def from_env(
        cls,
        db_path: Path | None = None,
        cache_dir: Path | None = None,
    ) -> "Settings":
        _load_dotenv_if_present(PROJECT_ROOT / ".env")
        creds_raw = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        creds_path = Path(creds_raw).expanduser() if creds_raw else None
        if creds_path is not None:
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(creds_path)

        gemini_model = os.environ.get("GEMINI_BATCH_MODEL", ALLOWED_GEMINI_BATCH_MODEL).strip()
        if "gemini-4" in gemini_model.lower():
            raise ValueError("配置禁止使用 Gemini 4 系列模型，请使用 gemini-3.8")

        embed_model = os.environ.get("LOCAL_EMBED_MODEL", DEFAULT_LOCAL_EMBED_MODEL).strip()
        onnx_dir_raw = os.environ.get("TZLAW_ONNX_MODEL_DIR", "").strip()
        onnx_model_dir = Path(onnx_dir_raw).expanduser() if onnx_dir_raw else DEFAULT_MODEL_DIR
        skill_dir = os.environ.get("SKILL_REFERENCE_DIR", "").strip()
        skill_kb = (
            Path(skill_dir).expanduser() / "坦桑尼亚法规知识库.md"
            if skill_dir
            else DEFAULT_SKILL_KB_PATH
        )

        return cls(
            project_root=PROJECT_ROOT,
            db_path=Path(db_path) if db_path else Path(os.environ.get("TZLAW_DB_PATH", DEFAULT_DB_PATH)),
            cache_dir=Path(cache_dir) if cache_dir else Path(os.environ.get("TZLAW_CACHE_DIR", DEFAULT_CACHE_DIR)),
            onnx_model_dir=onnx_model_dir,
            skill_kb_path=skill_kb,
            gcp_project_id=os.environ.get("GCP_PROJECT_ID", "").strip(),
            gcp_location=os.environ.get("GCP_LOCATION", "us-central1").strip(),
            credentials_path=creds_path,
            docai_location=os.environ.get("DOCAI_LOCATION", "us").strip(),
            docai_processor_id=os.environ.get("DOCAI_PROCESSOR_ID", "").strip(),
            gcs_batch_bucket=os.environ.get("GCS_BATCH_BUCKET", "").strip(),
            gemini_batch_model=gemini_model,
            gemini_embedding_model=embed_model,
        )

    def credentials_exists(self) -> bool:
        """仅检查凭据文件是否存在，绝不读取其内容。"""
        return bool(self.credentials_path and self.credentials_path.is_file())
