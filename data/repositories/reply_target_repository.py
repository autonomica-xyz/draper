from typing import Dict, List, Optional

from data.repositories.base import BaseRepository


class ReplyTargetRepository(BaseRepository):
    """Per-project reply targets (imported lists, X search hits).

    Targets are always scoped by ``project_id`` -- the project isolation
    rule means one project's target list is never visible to another.
    """

    def get(self, target_id: str) -> Optional[Dict]:
        return self.store.get_reply_target_record(target_id)

    def find_by_url(self, project_id: str, target_url: str) -> Optional[Dict]:
        return self.store.find_reply_target_by_url(project_id, target_url)

    def list(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict]:
        return self.store.list_reply_target_records(
            project_id=project_id, status=status, limit=limit
        )

    def save(self, record: Dict, replace: bool = True) -> None:
        return self.store.save_reply_target_record(record, replace=replace)

    def delete(self, target_id: str) -> bool:
        return self.store.delete_reply_target_record(target_id)
