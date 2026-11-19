"""Compatibility entry point for database-backed repository memory."""

from backend.services.repository_memory_service import RepositoryMemoryService

_repository_memory = RepositoryMemoryService()


def get_sakura_memory_service() -> RepositoryMemoryService:
    return _repository_memory
