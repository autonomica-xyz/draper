#!/usr/bin/env python3
"""
Typefully Publishing Provider
Implements PublishingProvider for Typefully API v2
"""

import os
import time
import mimetypes
import requests
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from .publishing_provider import (
    PublishingProvider,
    SocialAccount,
    PublishRequest,
    PublishResult,
    PublishErrorCode,
)


class TypefullyProvider(PublishingProvider):
    """Typefully API v2 implementation"""

    BASE_URL = "https://api.typefully.com/v2"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("TYPEFULLY_API_KEY")
        self._social_sets_cache = None

    def get_name(self) -> str:
        return "typefully"

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "draper/1.0",
        }

    def _get_social_sets(self) -> List[Dict]:
        """Fetch social sets (groups of connected accounts)"""
        if self._social_sets_cache:
            return self._social_sets_cache

        try:
            response = requests.get(
                f"{self.BASE_URL}/social-sets", headers=self._get_headers(), timeout=10
            )
            response.raise_for_status()
            data = response.json()
            self._social_sets_cache = data.get("results", [])
            return self._social_sets_cache
        except Exception as e:
            print(f"Error fetching Typefully social sets: {e}")
            return []

    def get_accounts(self) -> List[SocialAccount]:
        """Fetch connected accounts from Typefully.
        Each social set can publish to twitter and linkedin."""
        accounts = []
        social_sets = self._get_social_sets()

        for social_set in social_sets:
            set_id = str(social_set.get("id"))
            set_name = social_set.get("name", "Unnamed")
            handle = social_set.get("username", "")

            # Each Typefully social set supports twitter and linkedin
            for platform in ("twitter", "linkedin"):
                accounts.append(
                    SocialAccount(
                        account_id=f"typefully_{set_id}_{platform}",
                        platform=platform,
                        handle=handle,
                        display_name=f"{set_name} ({platform.title()})",
                        provider="typefully",
                        enabled=True,
                    )
                )

        return accounts

    def publish(self, request: PublishRequest) -> PublishResult:
        """
        Publish to Typefully via v2 API.

        Creates a draft on a social set with optional scheduling.
        account_id format: "typefully_{social_set_id}_{platform}"
        """
        # Extract social_set_id from account_id, or auto-discover
        account_id = request.account_id
        if not account_id or not account_id.startswith("typefully_"):
            accounts = self.get_accounts()
            for acct in accounts:
                if acct.platform == request.platform:
                    account_id = acct.account_id
                    break
            if not account_id or not account_id.startswith("typefully_"):
                return PublishResult(
                    success=False,
                    error=f"No Typefully account found for platform '{request.platform}'",
                    provider="typefully",
                    error_code=PublishErrorCode.ACCOUNT_NOT_FOUND,
                )

        parts = account_id.split("_")
        if len(parts) < 3:
            return PublishResult(
                success=False,
                error="Malformed account_id",
                provider="typefully",
                error_code=PublishErrorCode.INVALID_ACCOUNT,
            )

        social_set_id = int(parts[1])
        platform = parts[2] if len(parts) > 2 else request.platform

        # Map platform names to Typefully v2 platform keys
        platform_key = "x" if platform in ("twitter", "x") else platform

        is_reply = (
            request.content_type == "reply"
            or bool(request.reply_to_url)
            or bool(request.reply_to_post_id)
        )
        is_quote = (not is_reply) and (
            str(request.content_type or "").strip().lower() in {"quote", "quote_tweet", "quote-post"}
            or bool(request.quote_post_url)
        )

        # Build v2 payload: split threads into separate posts.
        # Replies and quotes are never split -- each is a single box pinned
        # to the target post (reply settings or quote_post_url).
        if is_reply or is_quote:
            posts = [{"text": request.content.strip()}]
        else:
            char_limit = 280 if platform in ("twitter", "x") else 3000
            posts = self._split_into_posts(request.content, request.content_type, char_limit)

        # Upload media files if provided
        if request.media_urls:
            media_ids = self._upload_media_files(social_set_id, request.media_urls)
            if media_ids and posts:
                posts[0]["media_ids"] = media_ids

        if is_quote and request.quote_post_url and posts:
            posts[0]["quote_post_url"] = request.quote_post_url

        platform_payload = {"enabled": True, "posts": posts}
        if is_reply:
            # Typefully v2 reply drafts: the reply target is passed as a
            # platform-level settings block.
            settings = {"reply_to_url": request.reply_to_url} if request.reply_to_url else {}
            if request.reply_to_post_id and not settings:
                settings = {"reply_to_id": request.reply_to_post_id}
            if settings:
                platform_payload["settings"] = settings

        payload = {"platforms": {platform_key: platform_payload}}

        # Scheduling
        if request.scheduled_at:
            payload["publish_at"] = request.scheduled_at.isoformat()
        elif request.schedule_next_slot:
            payload["publish_at"] = "next-free-slot"

        try:
            response = requests.post(
                f"{self.BASE_URL}/social-sets/{social_set_id}/drafts",
                headers=self._get_headers(),
                json=payload,
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            draft_id = data.get("id")

            scheduled = bool(payload.get("publish_at"))

            return PublishResult(
                success=True,
                draft_id=str(draft_id) if draft_id else None,
                url=f"https://typefully.com/drafts/{draft_id}" if draft_id else None,
                provider="typefully",
                scheduled=scheduled,
            )

        except requests.exceptions.HTTPError as e:
            return self._http_error_result(e)
        except Exception as e:
            return PublishResult(
                success=False,
                error=f"Typefully draft creation failed: {e}",
                provider="typefully",
                error_code=PublishErrorCode.PROVIDER_ERROR,
            )

    def _upload_media(self, social_set_id: int, file_path: str) -> Optional[str]:
        """Upload a media file to Typefully via presigned S3 URL.

        The v2 API requires the JSON key ``file_name`` (not ``filename``)
        on the upload request, and the presigned S3 PUT rejects requests
        that carry a ``Content-Type`` header (SignatureDoesNotMatch) --
        so the PUT body is sent bare.

        Args:
            social_set_id: The social set to upload for
            file_path: Local path or URL to the media file

        Returns:
            media_id string if successful, None otherwise
        """
        cleanup_path: Optional[str] = None

        # Defensive: publish should pass local paths, but accept remote URLs
        # by downloading to a temp file first.
        if str(file_path).lower().startswith(("http://", "https://")):
            try:
                dl = requests.get(file_path, timeout=60)
                dl.raise_for_status()
                suffix = Path(file_path.split("?")[0]).suffix or ""
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp.write(dl.content)
                    cleanup_path = tmp.name
                file_path = cleanup_path
            except Exception as e:
                print(f"Typefully media download failed for {file_path}: {e}")
                return None

        p = Path(file_path)
        filename = p.name
        content_type, _ = mimetypes.guess_type(file_path)
        content_type = content_type or "application/octet-stream"

        # Step 1: request presigned upload URL (key must be "file_name")
        try:
            resp = requests.post(
                f"{self.BASE_URL}/social-sets/{social_set_id}/media/upload",
                headers=self._get_headers(),
                json={"file_name": filename, "content_type": content_type},
                timeout=15,
            )
            if resp.status_code >= 400:
                print(
                    f"Typefully media upload request failed: HTTP {resp.status_code} "
                    f"- {resp.text[:200]}"
                )
                return None
            upload_data = resp.json()
        except Exception as e:
            print(f"Typefully media upload request failed: {e}")
            return None

        media_id = upload_data.get("media_id")
        upload_url = upload_data.get("upload_url")
        if not media_id or not upload_url:
            print(
                "Typefully media upload: missing media_id or upload_url in "
                f"response: {str(upload_data)[:200]}"
            )
            return None

        # Step 2: PUT file contents to the presigned S3 URL.
        # No Content-Type header here: the signature is computed without it.
        try:
            with open(file_path, "rb") as f:
                file_bytes = f.read()

            put_resp = requests.put(upload_url, data=file_bytes, timeout=60)
            if put_resp.status_code >= 400:
                print(
                    f"Typefully S3 upload failed: HTTP {put_resp.status_code} "
                    f"- {put_resp.text[:200]}"
                )
                return None
        except Exception as e:
            print(f"Typefully S3 upload failed: {e}")
            return None
        finally:
            if cleanup_path:
                try:
                    os.unlink(cleanup_path)
                except OSError:
                    pass

        # Step 3: poll for processing completion (up to 30s)
        for _ in range(15):
            try:
                status_resp = requests.get(
                    f"{self.BASE_URL}/social-sets/{social_set_id}/media/{media_id}",
                    headers=self._get_headers(),
                    timeout=10,
                )
                if status_resp.status_code == 200:
                    status_data = status_resp.json()
                    if status_data.get("status") == "ready":
                        return media_id
            except Exception:
                pass
            time.sleep(2)

        # Return media_id anyway -- it may still be usable
        return media_id

    def _upload_media_files(self, social_set_id: int, media_urls: List[str]) -> List[str]:
        """Upload multiple media files, returning list of media_ids."""
        media_ids = []
        for url_or_path in media_urls:
            mid = self._upload_media(social_set_id, url_or_path)
            if mid:
                media_ids.append(mid)
        return media_ids

    @staticmethod
    def _split_into_posts(
        content: str, content_type: str = "", char_limit: int = 280
    ) -> List[Dict]:
        """Split content into posts that respect platform character limits.

        Thread beats are detected from (in order of preference):
        1. ``---`/`---`/`---` line separators (common in drafted threads)
        2. ``N/M`` markers (e.g. ``1/7``) or bare ``N/`` markers (e.g. ``1/``)
        3. Typefully-style four-newline breaks (``\n\n\n\n``)

        Splitting runs when ``content_type == "thread"`` **or** any of the
        markers above are present — so callers that forget to set
        ``content_type`` still produce one tweet box per beat instead of a
        single blob.

        Each resulting beat is then enforced against ``char_limit``.
        """
        import re

        content = content.strip()
        # Strip metadata prefixes like "Platform: twitter\nContent Type: thread\n\n"
        content = re.sub(r"^Platform:\s*\w+\nContent Type:\s*\w+\n\n", "", content)
        content = content.strip()

        if not content:
            return [{"text": ""}]

        raw_parts = TypefullyProvider._split_thread_beats(content, content_type)

        # Enforce character limit on each part
        posts = []
        for text in raw_parts:
            if len(text) <= char_limit:
                posts.append({"text": text})
            else:
                posts.extend(
                    {"text": chunk} for chunk in TypefullyProvider._break_to_limit(text, char_limit)
                )

        return posts if posts else [{"text": content[:char_limit]}]

    @staticmethod
    def _split_thread_beats(content: str, content_type: str = "") -> List[str]:
        """Return thread beats from content, or ``[content]`` if not a thread."""
        import re

        # --- separators (standalone line of 3+ dashes)
        dash_parts = [p.strip() for p in re.split(r"\n\s*-{3,}\s*\n", content) if p.strip()]
        has_dashes = len(dash_parts) > 1

        # N/M or bare N/ markers at start-of-string or after blank line
        # Examples: "1/7\n...", "2/\n...", "1/ Hook"
        marker_re = re.compile(r"(?:\n\n+|\A)\s*\d+/(?:\d+)?\s*(?:\n+|\s+)")
        marker_parts = [p.strip() for p in marker_re.split(content) if p.strip()]
        has_markers = len(marker_parts) > 1

        # Typefully native: four-or-more newlines between tweets
        newline_parts = [p.strip() for p in re.split(r"\n{4,}", content) if p.strip()]
        has_newlines = len(newline_parts) > 1

        should_split = content_type == "thread" or has_dashes or has_markers or has_newlines
        if not should_split:
            return [content]

        # Prefer the strongest multi-beat signal
        if has_dashes and len(dash_parts) >= len(marker_parts):
            # After dash split, also peel any leading N/ markers left on beats
            return [TypefullyProvider._strip_leading_index(p) for p in dash_parts]
        if has_markers:
            return marker_parts
        if has_newlines:
            return [TypefullyProvider._strip_leading_index(p) for p in newline_parts]
        # content_type == thread but no markers — keep as one (char_limit may
        # still break it in the caller)
        return [content]

    @staticmethod
    def _strip_leading_index(text: str) -> str:
        """Remove a leading ``N/`` or ``N/M`` index from a beat, if present."""
        import re

        return re.sub(r"^\s*\d+/(?:\d+)?\s*(?:\n+|\s+)", "", text).strip()

    @staticmethod
    def _break_to_limit(text: str, limit: int) -> List[str]:
        """Break a single text into chunks that fit within the character limit.

        Tries to split at paragraph boundaries first, then sentence boundaries,
        then word boundaries as a last resort.
        """
        if len(text) <= limit:
            return [text]

        chunks = []
        remaining = text

        while remaining:
            remaining = remaining.strip()
            if len(remaining) <= limit:
                chunks.append(remaining)
                break

            # Try paragraph break (double newline)
            cut = TypefullyProvider._find_break(remaining, limit, "\n\n")
            if not cut:
                # Try single newline
                cut = TypefullyProvider._find_break(remaining, limit, "\n")
            if not cut:
                # Try sentence end (. or ! or ?)
                cut = TypefullyProvider._find_sentence_break(remaining, limit)
            if not cut:
                # Last resort: word boundary
                cut = remaining[:limit].rfind(" ")
                if cut <= 0:
                    cut = limit

            chunks.append(remaining[:cut].strip())
            remaining = remaining[cut:].strip()

        return [c for c in chunks if c]

    @staticmethod
    def _find_break(text: str, limit: int, delimiter: str) -> int:
        """Find the last occurrence of delimiter within limit."""
        idx = text[:limit].rfind(delimiter)
        return idx if idx > 0 else 0

    @staticmethod
    def _find_sentence_break(text: str, limit: int) -> int:
        """Find the last sentence-ending punctuation within limit."""
        import re

        # Look for '. ' or '! ' or '? ' or end-of-sentence followed by newline
        matches = list(re.finditer(r"[.!?](?:\s|$)", text[:limit]))
        if matches:
            last = matches[-1]
            return last.end()
        return 0

    def list_drafts_for_social_set(
        self,
        social_set_id: int,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict]:
        """List drafts (with stats) for one social set via the v2 API."""
        params = {"limit": limit}
        if status:
            params["status"] = status
        try:
            response = requests.get(
                f"{self.BASE_URL}/social-sets/{social_set_id}/drafts",
                headers=self._get_headers(),
                params=params,
                timeout=10,
            )
            response.raise_for_status()
            return response.json().get("results", [])
        except Exception as e:
            print(f"Error fetching Typefully drafts for set {social_set_id}: {e}")
            return []

    def delete_draft(self, social_set_id: Optional[int], draft_id: str) -> bool:
        """DELETE a Typefully draft so a scheduled item can be safely revised."""
        if not draft_id:
            return False
        if social_set_id is None:
            accounts = self.get_accounts()
            if not accounts:
                return False
            account_id = accounts[0].account_id
            parts = account_id.split("_")
            if len(parts) < 2:
                return False
            social_set_id = int(parts[1])
        try:
            response = requests.delete(
                f"{self.BASE_URL}/social-sets/{social_set_id}/drafts/{draft_id}",
                headers=self._get_headers(),
                timeout=15,
            )
            if response.status_code in {200, 202, 204, 404}:
                return True
            response.raise_for_status()
            return True
        except Exception as e:
            print(f"Typefully draft delete failed: {e}")
            return False

    def _draft_platform_payload(self, draft: Dict, platform: str) -> Dict:
        platforms = draft.get("platforms") or {}
        platform_key = "x" if platform in ("twitter", "x") else platform
        payload = platforms.get(platform_key) or platforms.get(platform) or {}
        return payload if isinstance(payload, dict) else {}

    def draft_blocks_inplace_update(
        self, social_set_id: Optional[int], draft_id: str, platform: str = "twitter"
    ) -> Optional[str]:
        """Return an error if in-place update would collapse threads or drop media."""
        if social_set_id is None:
            return "Cannot inspect Typefully draft without a social set id"
        draft = self.get_draft(int(social_set_id), draft_id)
        if not draft:
            return "Typefully draft not found for in-place update"
        platform_payload = self._draft_platform_payload(draft, platform)
        posts = platform_payload.get("posts") or draft.get("posts") or []
        if isinstance(posts, list) and len(posts) > 1:
            return (
                "In-place update refused for multi-post threads. "
                "Use unschedule_first=True instead."
            )
        for post in posts if isinstance(posts, list) else []:
            if isinstance(post, dict) and (post.get("media_ids") or post.get("media")):
                return (
                    "In-place update refused for media-bearing drafts. "
                    "Use unschedule_first=True instead."
                )
        settings = platform_payload.get("settings") or draft.get("settings") or {}
        if isinstance(settings, dict) and (
            settings.get("reply_to_url") or settings.get("reply_to_id")
        ):
            return (
                "In-place update refused for reply drafts. "
                "Use unschedule_first=True instead."
            )
        for post in posts if isinstance(posts, list) else []:
            if isinstance(post, dict) and post.get("quote_post_url"):
                return (
                    "In-place update refused for quote drafts. "
                    "Use unschedule_first=True instead."
                )
        return None

    def update_draft_text(
        self,
        social_set_id: Optional[int],
        draft_id: str,
        content: str,
        platform: str = "twitter",
    ) -> bool:
        """PATCH draft copy in place so the existing schedule slot is kept.

        Multi-post, media-bearing, and reply drafts are refused so thread
        structure and attachments are not collapsed.
        """
        if not draft_id:
            return False
        if social_set_id is None:
            accounts = self.get_accounts()
            if not accounts:
                return False
            parts = accounts[0].account_id.split("_")
            if len(parts) < 2:
                return False
            social_set_id = int(parts[1])
        blocked = self.draft_blocks_inplace_update(social_set_id, draft_id, platform=platform)
        if blocked:
            print(blocked)
            return False
        platform_key = "x" if platform in ("twitter", "x") else platform
        draft = self.get_draft(int(social_set_id), draft_id) or {}
        existing = self._draft_platform_payload(draft, platform)
        posts = list(existing.get("posts") or [{"text": ""}])
        if not posts:
            posts = [{"text": ""}]
        first = dict(posts[0]) if isinstance(posts[0], dict) else {"text": str(posts[0])}
        first["text"] = (content or "").strip()
        posts[0] = first
        platform_payload = {"enabled": True, "posts": posts}
        if existing.get("settings"):
            platform_payload["settings"] = existing.get("settings")
        payload = {"platforms": {platform_key: platform_payload}}
        if draft.get("publish_at"):
            payload["publish_at"] = draft.get("publish_at")
        try:
            response = requests.patch(
                f"{self.BASE_URL}/social-sets/{social_set_id}/drafts/{draft_id}",
                headers=self._get_headers(),
                json=payload,
                timeout=15,
            )
            response.raise_for_status()
            return True
        except Exception as e:
            print(f"Typefully draft update failed: {e}")
            return False

    def get_draft(self, social_set_id: int, draft_id: str) -> Optional[Dict]:
        """Fetch a single draft (with stats) by id; None when absent.

        Used by reply-metrics sync and the scheduled-reviews reconciler to
        reconcile local ``scheduled`` state with the provider's truth.
        """
        for draft in self.list_drafts_for_social_set(social_set_id):
            if str(draft.get("id")) == str(draft_id):
                return draft
        return None

    def _http_error_result(self, e) -> PublishResult:
        """Build error result from HTTP error"""
        error_msg = f"Typefully API error: {e.response.status_code}"
        try:
            error_data = e.response.json()
            detail = (
                error_data.get("message")
                or error_data.get("detail")
                or error_data.get("error")
                or str(error_data)
            )
            error_msg += f" - {detail}"
        except Exception:
            error_msg += f" - {e.response.text[:200]}"
        error_code = PublishErrorCode.PROVIDER_ERROR
        status_code = getattr(getattr(e, "response", None), "status_code", None)
        policy_blob = error_msg.lower()
        try:
            error_data = e.response.json()
            nested = error_data.get("error") if isinstance(error_data, dict) else None
            if isinstance(nested, dict):
                policy_blob += " " + str(nested.get("code") or "").lower()
                policy_blob += " " + str(nested.get("message") or "").lower()
            elif isinstance(error_data, dict):
                policy_blob += " " + str(error_data.get("code") or "").lower()
        except Exception:
            pass
        if status_code == 403 and (
            "x_policy_reply_publish_blocked" in policy_blob
            or "publishing or scheduling replies" in policy_blob
            or "you can create reply drafts" in policy_blob
        ):
            error_code = PublishErrorCode.REPLY_PUBLISH_BLOCKED
        elif status_code == 401 or status_code == 403:
            error_code = PublishErrorCode.AUTH_FAILED
        elif status_code == 429:
            error_code = PublishErrorCode.RATE_LIMITED
        return PublishResult(
            success=False,
            error=error_msg,
            provider="typefully",
            error_code=error_code,
        )

    def get_analytics(self, account_id: Optional[str] = None) -> Dict:
        """
        Fetch analytics from Typefully.
        Returns aggregated stats across all social sets or for a specific account.
        """
        social_sets = self._get_social_sets()

        if not social_sets:
            return {"error": "No social sets found"}

        target_set_id = None
        if account_id and account_id.startswith("typefully_"):
            parts = account_id.split("_")
            if len(parts) >= 2:
                target_set_id = int(parts[1])

        all_posts = []

        for social_set in social_sets:
            set_id = social_set.get("id")

            if target_set_id and set_id != target_set_id:
                continue

            try:
                response = requests.get(
                    f"{self.BASE_URL}/social-sets/{set_id}/drafts",
                    headers=self._get_headers(),
                    params={"status": "published", "limit": 50},
                    timeout=10,
                )
                response.raise_for_status()
                data = response.json()
                posts = data.get("results", [])
                all_posts.extend(posts)
            except Exception as e:
                print(f"Error fetching analytics for set {set_id}: {e}")

        total_posts = len(all_posts)
        total_impressions = 0
        total_likes = 0
        total_retweets = 0
        total_comments = 0

        for post in all_posts:
            stats = post.get("stats", {})
            total_impressions += stats.get("impressions", 0)
            total_likes += stats.get("likes", 0)
            total_retweets += stats.get("retweets", 0)
            total_comments += stats.get("comments", 0)

        total_engagement = total_likes + total_retweets + total_comments
        avg_engagement_rate = (
            (total_engagement / total_impressions * 100) if total_impressions > 0 else 0
        )

        return {
            "provider": "typefully",
            "total_posts": total_posts,
            "total_impressions": total_impressions,
            "total_engagement": total_engagement,
            "avg_engagement_rate": round(avg_engagement_rate, 2),
            "posts": all_posts,
        }
