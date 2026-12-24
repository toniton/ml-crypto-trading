from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel
from pydantic.alias_generators import to_camel, to_snake

from src.configuration.trading_config import TradingConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_blob_repository import PostgresBlobRepository
from src.database.repositories.providers.postgres_commit_repository import PostgresCommitRepository
from src.database.repositories.providers.postgres_ref_repository import PostgresRefRepository
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.vcs.application.semantic_merge import SemanticMergeEngine
from src.vcs.core.hashing import Hashing
from src.vcs.core.serializer import Serializer
from src.vcs.domain import (
    Blob,
    BlobNotFoundError,
    Commit,
    CommitNotFoundError,
    ConfigChange,
    InvalidReferenceError,
    MergePreview,
    MergeResult,
    MergeStatus,
    Reference,
    VcsError,
)


class VCSService(ApplicationLoggingMixin):
    _db_manager: DatabaseManager

    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager

    @property
    def db_manager(self) -> DatabaseManager:
        return self._db_manager

    def resolve_commit_hash(self, commit_hash_or_ref: str) -> str:
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)

            # 1. Build candidates list in priority order
            candidates = [commit_hash_or_ref]
            if commit_hash_or_ref in ("refs/heads/main", "main", "HEAD"):
                for alias in ("refs/heads/main", "main", "HEAD"):
                    if alias not in candidates:
                        candidates.append(alias)
            elif commit_hash_or_ref.startswith("refs/heads/"):
                short_name = commit_hash_or_ref[len("refs/heads/"):]
                candidates.append(short_name)
            else:
                candidates.append(f"refs/heads/{commit_hash_or_ref}")
                if not commit_hash_or_ref.startswith("backtest/"):
                    candidates.append(f"refs/heads/backtest/{commit_hash_or_ref}")

            for cand in candidates:
                ref_obj = ref_repo.get_by_name(cand)
                if ref_obj:
                    return ref_obj.commit_hash

            # 2. Check if it's a direct commit hash
            commit_repo = uow.get_repository(PostgresCommitRepository)
            commit_obj = commit_repo.get_by_hash(commit_hash_or_ref)
            if commit_obj:
                return commit_obj.hash

        raise InvalidReferenceError(f"Could not resolve '{commit_hash_or_ref}' to a valid commit or reference.")

    def head(self, ref: str = "HEAD") -> Commit:
        commit_hash = self.resolve_commit_hash(ref)
        with self._db_manager.get_unit_of_work() as uow:
            commit_repo = uow.get_repository(PostgresCommitRepository)
            commit = commit_repo.get_by_hash(commit_hash)
            if not commit:
                raise CommitNotFoundError(commit_hash)
            return commit

    def get_blob(self, commit_hash_or_ref: str) -> Blob:
        commit_hash = self.resolve_commit_hash(commit_hash_or_ref)
        with self._db_manager.get_unit_of_work() as uow:
            commit_repo = uow.get_repository(PostgresCommitRepository)
            blob_repo = uow.get_repository(PostgresBlobRepository)

            commit = commit_repo.get_by_hash(commit_hash)
            if not commit:
                raise CommitNotFoundError(commit_hash)

            blob = blob_repo.get_by_hash(commit.blob_hash)
            if not blob:
                raise BlobNotFoundError(commit.blob_hash)

            self.app_logger.debug(f"Checked out blob for commit {commit_hash[:8]}")
            return blob

    def checkout(self, commit_hash_or_ref: str) -> Dict[str, Any]:
        blob = self.get_blob(commit_hash_or_ref)
        return blob.content

    def diff(self, ref_a: str, ref_b: str) -> List[ConfigChange]:
        config_a = self.checkout(ref_a) if ref_a else {}
        config_b = self.checkout(ref_b) if ref_b else {}
        return self.compute_config_diff(config_a, config_b)

    @classmethod
    def _normalize_portfolio_keys(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        snake_items: dict[str, Any] = {}
        camel_items: dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key_str = str(raw_key)
            normalized_val = cls._normalize_portfolio_keys(raw_val)
            snake_key = to_snake(key_str)
            if snake_key != key_str and to_camel(snake_key) == key_str:
                camel_items[snake_key] = normalized_val
            else:
                snake_items[key_str] = normalized_val
        return {**snake_items, **camel_items}

    @classmethod
    def compute_config_diff(
        cls, config_a: Dict[str, Any], config_b: Dict[str, Any]
    ) -> List[ConfigChange]:
        changes: List[ConfigChange] = []

        def diff_nested(prefix: str, obj_a: Any, obj_b: Any):
            if isinstance(obj_a, dict) and isinstance(obj_b, dict):
                all_subkeys = sorted(set(obj_a.keys()) | set(obj_b.keys()))
                for subk in all_subkeys:
                    child_prefix = f"{prefix}.{subk}" if prefix else subk
                    diff_nested(child_prefix, obj_a.get(subk), obj_b.get(subk))
            elif isinstance(obj_a, dict) and obj_b is None:
                for subk in sorted(obj_a.keys()):
                    child_prefix = f"{prefix}.{subk}" if prefix else subk
                    diff_nested(child_prefix, obj_a.get(subk), None)
            elif obj_a is None and isinstance(obj_b, dict):
                for subk in sorted(obj_b.keys()):
                    child_prefix = f"{prefix}.{subk}" if prefix else subk
                    diff_nested(child_prefix, None, obj_b.get(subk))
            elif obj_a != obj_b:
                changes.append(
                    ConfigChange(
                        path=prefix,
                        old_value=obj_a,
                        new_value=obj_b,
                        reason="",
                    )
                )

        all_top = set(config_a.keys()) | set(config_b.keys())
        all_top.discard("assets")
        for key in sorted(all_top):
            va = config_a.get(key)
            vb = config_b.get(key)
            if key == "portfolio":
                va = cls._normalize_portfolio_keys(va)
                vb = cls._normalize_portfolio_keys(vb)
            if va != vb:
                if isinstance(va, dict) or isinstance(vb, dict):
                    diff_nested(key, va, vb)
                else:
                    changes.append(
                        ConfigChange(
                            path=key,
                            old_value=va,
                            new_value=vb,
                            reason="",
                        )
                    )

        assets_a = config_a.get("assets", []) or []
        assets_b = config_b.get("assets", []) or []

        def asset_key(a: Dict[str, Any]) -> str:
            base = str(a.get("base_ticker_symbol", "")).upper()
            quote = str(a.get("quote_ticker_symbol", "")).upper()
            name = str(a.get("name", ""))
            return f"{base}_{quote}" if (base and quote) else name

        map_a = {asset_key(a): a for a in assets_a if isinstance(a, dict)}
        map_b = {asset_key(b): b for b in assets_b if isinstance(b, dict)}
        all_assets = list(dict.fromkeys(list(map_a.keys()) + list(map_b.keys())))

        for sym in all_assets:
            if sym in map_a and sym not in map_b:
                changes.append(
                    ConfigChange(
                        path=f"assets.{sym}",
                        old_value=map_a[sym],
                        new_value=None,
                        reason="Asset removed",
                    )
                )
            elif sym not in map_a and sym in map_b:
                changes.append(
                    ConfigChange(
                        path=f"assets.{sym}",
                        old_value=None,
                        new_value=map_b[sym],
                        reason="Asset added",
                    )
                )
            else:
                aa = map_a[sym]
                ab = map_b[sym]
                all_fields = set(aa.keys()) | set(ab.keys())
                for field in sorted(all_fields):
                    fa = aa.get(field)
                    fb = ab.get(field)
                    if field == "portfolio":
                        fa = cls._normalize_portfolio_keys(fa)
                        fb = cls._normalize_portfolio_keys(fb)
                    if fa == fb:
                        continue
                    if field == "strategies":
                        strats_a = {
                            (s.get("name") or s.get("class_name") or str(i)): s
                            for i, s in enumerate(fa or [])
                            if isinstance(s, dict)
                        }
                        strats_b = {
                            (s.get("name") or s.get("class_name") or str(i)): s
                            for i, s in enumerate(fb or [])
                            if isinstance(s, dict)
                        }
                        all_strats = list(
                            dict.fromkeys(list(strats_a.keys()) + list(strats_b.keys()))
                        )
                        for sname in all_strats:
                            if sname in strats_a and sname not in strats_b:
                                changes.append(
                                    ConfigChange(
                                        path=f"assets.{sym}.strategies.{sname}",
                                        operation="remove",
                                        old_value=strats_a[sname],
                                        new_value=None,
                                        reason="Strategy removed",
                                    )
                                )
                            elif sname not in strats_a and sname in strats_b:
                                changes.append(
                                    ConfigChange(
                                        path=f"assets.{sym}.strategies.{sname}",
                                        operation="add",
                                        old_value=None,
                                        new_value=strats_b[sname],
                                        reason="Strategy added",
                                    )
                                )
                            else:
                                sa = strats_a[sname]
                                sb = strats_b[sname]
                                for skey in sorted(set(sa.keys()) | set(sb.keys())):
                                    s_va = sa.get(skey)
                                    s_vb = sb.get(skey)
                                    if s_va != s_vb:
                                        if isinstance(s_va, dict) or isinstance(s_vb, dict):
                                            diff_nested(
                                                f"assets.{sym}.strategies.{sname}.{skey}",
                                                s_va,
                                                s_vb,
                                            )
                                        else:
                                            changes.append(
                                                ConfigChange(
                                                    path=f"assets.{sym}.strategies.{sname}.{skey}",
                                                    old_value=s_va,
                                                    new_value=s_vb,
                                                    reason="",
                                                )
                                            )
                    elif isinstance(fa, dict) or isinstance(fb, dict):
                        diff_nested(f"assets.{sym}.{field}", fa, fb)
                    else:
                        changes.append(
                            ConfigChange(
                                path=f"assets.{sym}.{field}",
                                old_value=fa,
                                new_value=fb,
                                reason="",
                            )
                        )

        return changes

    def commit(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            content: Union[BaseModel, Dict[str, Any]],
            author: str,
            message: str,
            ref: str = "HEAD",
            metadata: Optional[Dict[str, Any]] = None,
            timestamp: Optional[datetime] = None,
    ) -> Commit:
        if metadata is None:
            metadata = {}

        canonical_dict = Serializer.to_canonical_dict(content)
        blob_hash = Hashing.compute_blob_hash(canonical_dict)
        now = timestamp if timestamp is not None else datetime.now(timezone.utc)

        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            commit_repo = uow.get_repository(PostgresCommitRepository)
            blob_repo = uow.get_repository(PostgresBlobRepository)

            # Row lock on the reference pointer to guarantee atomicity and prevent concurrent lost updates
            existing_ref = ref_repo.get_by_name(ref, lock_for_update=True)
            if not existing_ref and ref in ("HEAD", "refs/heads/main", "main"):
                for alias in ("HEAD", "refs/heads/main", "main"):
                    if found := ref_repo.get_by_name(alias, lock_for_update=True):
                        existing_ref = found
                        break
            parent_hash = existing_ref.commit_hash if existing_ref else None

            # 1. Save blob (deduplicated)
            blob = Blob(hash=blob_hash, content=canonical_dict, created_at=now)
            blob_repo.save_blob(blob)

            # 2. Compute deterministic commit hash & save commit
            commit_hash = Hashing.compute_commit_hash(
                blob_hash=blob_hash,
                parent_hash=parent_hash,
                author=author,
                message=message,
                metadata=metadata,
                timestamp=now,
            )
            existing_commit = commit_repo.get_by_hash(commit_hash)
            commit_obj = existing_commit or Commit(
                hash=commit_hash,
                blob_hash=blob_hash,
                parent_hash=parent_hash,
                author=author,
                message=message,
                metadata=metadata,
                created_at=now,
            )
            if existing_commit is None:
                commit_repo.save_commit(commit_obj)

            # 3. Move reference pointer (and sync aliases if HEAD/main)
            ref_repo.set_reference(ref, commit_hash)
            if ref in ("HEAD", "refs/heads/main", "main"):
                ref_repo.set_reference("HEAD", commit_hash)
                ref_repo.set_reference("refs/heads/main", commit_hash)

            self.app_logger.info(f"Committed snapshot {commit_hash[:8]} to ref '{ref}' by {author}")
            return commit_obj

    def seed_if_empty(
            self,
            content: Union[BaseModel, Dict[str, Any]],
            author: str,
            message: str,
            ref: str = "HEAD",
    ) -> Optional[Commit]:
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            existing_ref = ref_repo.get_by_name(ref)
            if not existing_ref and ref in ("HEAD", "refs/heads/main", "main"):
                for alias in ("HEAD", "refs/heads/main", "main"):
                    if found := ref_repo.get_by_name(alias):
                        existing_ref = found
                        break
            if existing_ref:
                self.app_logger.info("Config store already seeded for ref '%s'", ref)
                if ref in ("HEAD", "refs/heads/main", "main"):
                    ref_repo.set_reference("HEAD", existing_ref.commit_hash)
                    ref_repo.set_reference("refs/heads/main", existing_ref.commit_hash)
                return None
        return self.commit(content, author=author, message=message, ref=ref)

    def reset(self, ref: str, commit_hash_or_ref: str) -> Reference:
        target_commit_hash = self.resolve_commit_hash(commit_hash_or_ref)
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            ref_repo.get_by_name(ref, lock_for_update=True)

            ref_result = ref_repo.set_reference(ref, target_commit_hash)
            self.app_logger.info(f"Reset ref '{ref}' pointer to {target_commit_hash[:8]}")
            return ref_result

    def branch(self, name: str, from_ref: str = "HEAD") -> Reference:
        target_commit_hash = self.resolve_commit_hash(from_ref)
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            ref_result = ref_repo.set_reference(name, target_commit_hash)
            self.app_logger.info(f"Created branch '{name}' pointing to {target_commit_hash[:8]}")
            return ref_result

    def log(self, ref: str = "HEAD", limit: int = 100) -> List[Commit]:
        start_commit_hash = self.resolve_commit_hash(ref)
        with self._db_manager.get_unit_of_work() as uow:
            commit_repo = uow.get_repository(PostgresCommitRepository)
            return commit_repo.get_log(start_commit_hash, limit=limit)

    def list_branches(self, prefix: str = "refs/heads/") -> List[Reference]:
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            refs = ref_repo.list_all()
            return [r for r in refs if r.name.startswith(prefix) or r.name in ("HEAD", "main")]

    def delete_branch(self, name: str) -> bool:
        if name in ("HEAD", "refs/heads/main", "main"):
            raise VcsError(f"Cannot delete protected branch '{name}'")
        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            return ref_repo.delete_reference(name)

    def find_merge_base(self, commit_a: str, commit_b: str) -> Optional[str]:
        hash_a = self.resolve_commit_hash(commit_a)
        hash_b = self.resolve_commit_hash(commit_b)

        if hash_a == hash_b:
            return hash_a

        with self._db_manager.get_unit_of_work() as uow:
            commit_repo = uow.get_repository(PostgresCommitRepository)

            # Traverse ancestors of A
            ancestors_a: Dict[str, int] = {}
            queue = [(hash_a, 0)]
            visited = set()

            while queue:
                current_h, depth = queue.pop(0)
                if current_h in visited:
                    continue
                visited.add(current_h)
                ancestors_a[current_h] = depth

                c = commit_repo.get_by_hash(current_h)
                if not c:
                    continue
                if c.parent_hash:
                    queue.append((c.parent_hash, depth + 1))
                if parents := c.metadata.get("parents"):
                    for p in parents:
                        queue.append((p, depth + 1))

            # Traverse ancestors of B and find first match
            queue_b = [(hash_b, 0)]
            visited_b = set()
            candidates = []

            while queue_b:
                current_h, depth = queue_b.pop(0)
                if current_h in visited_b:
                    continue
                visited_b.add(current_h)

                if current_h in ancestors_a:
                    candidates.append((ancestors_a[current_h] + depth, current_h))

                c = commit_repo.get_by_hash(current_h)
                if not c:
                    continue
                if c.parent_hash:
                    queue_b.append((c.parent_hash, depth + 1))
                if parents := c.metadata.get("parents"):
                    for p in parents:
                        queue_b.append((p, depth + 1))

            if candidates:
                candidates.sort(key=lambda x: x[0])
                return candidates[0][1]

        return None

    def preview_merge(
        self,
        source_ref_or_commit: str,
        target_ref: str = "refs/heads/main",
    ) -> MergePreview:
        source_hash = self.resolve_commit_hash(source_ref_or_commit)
        try:
            target_hash = self.resolve_commit_hash(target_ref)
        except InvalidReferenceError:
            target_hash = self.resolve_commit_hash("HEAD")

        merge_base = self.find_merge_base(target_hash, source_hash)
        if not merge_base:
            merge_base = target_hash

        can_fast_forward = merge_base == target_hash

        if source_hash == target_hash:
            return MergePreview(
                status=MergeStatus.CLEAN,
                merge_base_hash=merge_base,
                target_head_hash=target_hash,
                source_commit_hash=source_hash,
                can_fast_forward=True,
                conflicts=[],
                merged_config=self.checkout(source_hash),
            )

        base_config = self.checkout(merge_base)
        ours_config = self.checkout(target_hash)
        theirs_config = self.checkout(source_hash)

        merged_config, conflicts = SemanticMergeEngine.merge(base_config, ours_config, theirs_config)

        # Validate merged configuration structure
        validation_errors: List[str] = []
        try:
            TradingConfig.model_validate(merged_config)
        except Exception as exc:
            validation_errors.append(str(exc))

        status = MergeStatus.FAST_FORWARD if can_fast_forward and not conflicts else (
            MergeStatus.CONFLICT if conflicts else MergeStatus.CLEAN
        )

        return MergePreview(
            status=status,
            merge_base_hash=merge_base,
            target_head_hash=target_hash,
            source_commit_hash=source_hash,
            can_fast_forward=can_fast_forward,
            conflicts=conflicts,
            merged_config=merged_config,
            validation_errors=validation_errors,
        )

    def merge(
            self,
            source_ref_or_commit: str,
            target_ref: str = "refs/heads/main",
            author: str = "user",
            message: Optional[str] = None,
            expected_target_head: Optional[str] = None,
            resolved_config: Optional[Dict[str, Any]] = None,
    ) -> MergeResult:
        source_hash = self.resolve_commit_hash(source_ref_or_commit)
        target_hash = self.resolve_commit_hash(target_ref)

        if expected_target_head and target_hash != expected_target_head:
            exp_short = expected_target_head[:8]
            act_short = target_hash[:8]
            raise VcsError(
                f"Target HEAD changed since merge preview: expected {exp_short}, actual is {act_short}."
            )

        final_config: Dict[str, Any]
        if resolved_config is not None:
            final_config = resolved_config
        else:
            preview = self.preview_merge(source_ref_or_commit, target_ref)
            if preview.conflicts:
                raise VcsError(
                    f"Cannot auto-merge with {len(preview.conflicts)} unresolved conflicts."
                )
            if not preview.merged_config:
                raise VcsError("Merged configuration is empty.")
            final_config = preview.merged_config

        validated = TradingConfig.model_validate(final_config)

        canonical_dict = Serializer.to_canonical_dict(validated)
        blob_hash = Hashing.compute_blob_hash(canonical_dict)
        now = datetime.now(timezone.utc)

        merge_msg = message or f"Merge '{source_ref_or_commit}' into {target_ref}"
        metadata = {
            "parents": [target_hash, source_hash],
            "merge_source": source_ref_or_commit,
            "merge_target": target_ref,
        }

        with self._db_manager.get_unit_of_work() as uow:
            ref_repo = uow.get_repository(PostgresRefRepository)
            commit_repo = uow.get_repository(PostgresCommitRepository)
            blob_repo = uow.get_repository(PostgresBlobRepository)

            # Optimistic lock on target ref
            existing_ref = ref_repo.get_by_name(target_ref, lock_for_update=True)
            if not existing_ref and target_ref in ("refs/heads/main", "main", "HEAD"):
                for alias in ("refs/heads/main", "main", "HEAD"):
                    if found := ref_repo.get_by_name(alias, lock_for_update=True):
                        existing_ref = found
                        break
            if existing_ref and existing_ref.commit_hash != target_hash:
                raise VcsError("Target branch was updated concurrently.")

            # Save blob
            blob = Blob(hash=blob_hash, content=canonical_dict, created_at=now)
            blob_repo.save_blob(blob)

            # Compute merge commit hash & save
            commit_hash = Hashing.compute_commit_hash(
                blob_hash=blob_hash,
                parent_hash=target_hash,
                author=author,
                message=merge_msg,
                metadata=metadata,
                timestamp=now,
            )
            commit_obj = Commit(
                hash=commit_hash,
                blob_hash=blob_hash,
                parent_hash=target_hash,
                author=author,
                message=merge_msg,
                metadata=metadata,
                created_at=now,
            )
            commit_repo.save_commit(commit_obj)

            # Update target ref and HEAD/main aliases
            ref_repo.set_reference(target_ref, commit_hash)
            if target_ref in ("refs/heads/main", "main", "HEAD"):
                ref_repo.set_reference("HEAD", commit_hash)
                ref_repo.set_reference("refs/heads/main", commit_hash)

            self.app_logger.info(
                f"Successfully created merge commit {commit_hash[:8]} on '{target_ref}'"
            )

            return MergeResult(
                merge_commit_hash=commit_hash,
                target_ref=target_ref,
                source_commit_hash=source_hash,
                status="MERGED",
                message=merge_msg,
                parents=[target_hash, source_hash],
            )
