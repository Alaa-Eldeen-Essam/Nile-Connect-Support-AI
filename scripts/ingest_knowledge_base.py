from app.config import AppConfig
from app.services.rag_service import RagService

if __name__ == "__main__":
    import sys

    count = RagService(AppConfig.from_env()).ensure_index(rebuild="--rebuild" in sys.argv)
    print(f"Knowledge-base ingestion complete: {count} chunks added.")
