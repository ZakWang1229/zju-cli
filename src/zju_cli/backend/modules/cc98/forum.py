"""CC98 forum listing and reading workflows."""
import re
import threading
import time
from urllib.parse import quote

from zju_cli.shared.errors import InputError

from .adapter import Cc98HttpClient, identifier


def ubb_to_text(content):
    text = str(content or "")
    for tag, label in (
        ("img", "图片"),
        ("video", "视频"),
        ("audio", "音频"),
        ("upload", "文件"),
    ):
        text = re.sub(
            rf"\[{tag}(?:=[^\]]*)?\]([\s\S]*?)\[/{tag}\]",
            lambda match: f"[{label}: {match[1]}]",
            text,
            flags=re.I,
        )
    text = re.sub(
        r"\[upload(?:=[^\]]*)?\](https?://[^\s\[]+)",
        r"[文件: \1]",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\[url=([^\]]*)\]([\s\S]*?)\[/url\]",
        r"\2 (\1)",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\[url\]([\s\S]*?)\[/url\]",
        r"\1",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\[quote\]", "\n> [引用] ", text, flags=re.I
    )
    text = re.sub(r"\[/quote\]", "\n", text, flags=re.I)
    text = re.sub(
        r"\[/?(?:b|i|u|del|center|left|right|line|noubb|"
        r"color|size|font|align|bg|sound|upload)"
        r"(?:=[^\]]*)?\]",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\[(?:ac|em|cc98|tb|ms)\d+\]",
        "[表情]",
        text,
        flags=re.I,
    )
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def topic(value):
    return {
        "id": value.get("id"),
        "title": value.get("title"),
        "boardId": value.get("boardId"),
        "boardName": value.get("boardName"),
        "author": (
            "(匿名)"
            if value.get("isAnonymous")
            else value.get("userName")
        ),
        "replyCount": value.get("replyCount"),
        "hitCount": value.get("hitCount"),
        "likeCount": value.get("likeCount"),
        "createTime": value.get("time"),
        "lastPostTime": value.get("lastPostTime"),
    }


def post(value):
    result = {
        "floor": value.get("floor"),
        "author": (
            "(匿名" + (value.get("userName") or "") + ")"
            if value.get("isAnonymous")
            else value.get("userName")
        ),
        "time": value.get("time"),
        "content": (
            "(已删除)"
            if value.get("isDeleted")
            else ubb_to_text(value.get("content"))
        ),
        "likeCount": value.get("likeCount"),
        "dislikeCount": value.get("dislikeCount"),
    }
    if value.get("awards"):
        result["awards"] = [
            f"{award.get('content', '')}"
            f"({award.get('reason') or ''})"
            for award in value["awards"][:5]
        ]
    return result


class Cc98ForumAdapter:
    """CC98 forum paths and response normalization."""

    def __init__(self, session):
        self.http = (
            session
            if isinstance(session, Cc98HttpClient)
            else Cc98HttpClient(session)
        )

    def me(self):
        return self.http.json("GET", "/me")

    def topic_detail(self, topic_id):
        return self.http.json("GET", f"/topic/{topic_id}")

    def posts(self, topic_id, *, offset, size):
        rows = self.http.paged(
            f"/Topic/{topic_id}/post",
            offset=offset,
            size=size,
        )
        return [post(value) for value in rows]

    def boards(self):
        return [
            {
                "area": area.get("name"),
                "boards": [
                    {
                        "id": board.get("id"),
                        "name": board.get("name"),
                        "description": (
                            board.get("description") or ""
                        )[:50],
                        "todayCount": board.get("todayCount"),
                    }
                    for board in area.get("boards", [])
                ],
            }
            for area in self.http.json("GET", "/Board/all")
        ]

    def user(self, *, user_id=None, name=None):
        path = (
            f"/user/{user_id}"
            if user_id is not None
            else "/user/name/" + quote(name, safe="")
        )
        return self.http.json("GET", path)

    def recent_topics(self, user_id, *, offset, size):
        rows = self.http.paged(
            f"/user/{user_id}/recent-topic",
            offset=offset,
            size=size,
            params={"userid": user_id},
        )
        return [topic(value) for value in rows]

    def hot(self, ranking):
        if ranking == "today":
            data = self.http.json("GET", "/config/index").get(
                "hotTopic", []
            )
        else:
            data = self.http.json("GET", "/topic/hot-" + ranking)
        return data

    def new_topics(self, *, offset, size):
        return [
            topic(value)
            for value in self.http.paged(
                "/topic/new", offset=offset, size=size
            )
        ]

    def board_topics(self, board_id, *, best, offset, size):
        path = (
            f"/topic/best/board/{board_id}"
            if best
            else f"/board/{board_id}/topic"
        )
        return [
            topic(value)
            for value in self.http.paged(
                path, offset=offset, size=size
            )
        ]

    def search(self, keyword, *, offset, size):
        return [
            topic(value)
            for value in self.http.get(
                "/topic/search",
                params={
                    "keyword": keyword,
                    "from": offset,
                    "size": size,
                },
                search=True,
            )
        ]


class Cc98ForumService:
    """Forum validation, pagination, rate limiting, and read workflows."""

    def __init__(
        self, read, *, sleep=None, clock=None
    ):
        self.read = read
        self.sleep = sleep
        self.clock = clock
        self.last_search = 0.0
        self._search_lock = threading.Lock()

    def _read(self, operation, webvpn_mode=None):
        return self.read(
            operation, webvpn_mode=webvpn_mode
        )

    def _now(self):
        return self.clock() if self.clock else time.monotonic()

    def _wait(self):
        if self.sleep is None:
            return
        wait = max(0, 1 - (self._now() - self.last_search))
        if wait:
            self.sleep(wait)

    @staticmethod
    def _page(offset, size):
        if (
            type(offset) is not int
            or offset < 0
            or type(size) is not int
            or not 1 <= size <= 20
        ):
            raise InputError(
                "offset must be non-negative and size must be "
                "between 1 and 20"
            )

    def posts(
        self, id, offset=0, size=10, webvpn_mode=None
    ):
        self._page(offset, size)
        topic_id = identifier(id)

        def fetch(adapter):
            thread = adapter.topic_detail(topic_id)
            posts = adapter.posts(
                topic_id, offset=offset, size=size
            )
            return {
                "topic": topic(thread),
                "totalFloors": (thread.get("replyCount") or 0) + 1,
                "nextFrom": offset + len(posts),
                "posts": posts,
            }

        return self._read(
            lambda session: fetch(Cc98ForumAdapter(session)),
            webvpn_mode,
        )

    def search(
        self, keyword, offset=0, size=20, webvpn_mode=None
    ):
        self._page(offset, size)
        if not isinstance(keyword, str) or not keyword.strip():
            raise InputError("Search query must not be empty")
        with self._search_lock:
            self._wait()
            try:
                topics = self._read(
                    lambda session: Cc98ForumAdapter(
                        session
                    ).search(
                        keyword, offset=offset, size=size
                    ),
                    webvpn_mode,
                )
                return {
                    "nextFrom": offset + len(topics),
                    "topics": topics,
                    "count": len(topics),
                }
            finally:
                self.last_search = self._now()

    def hot(
        self,
        range="today",
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        self._page(offset, size)
        if range not in {"today", "weekly", "monthly"}:
            raise InputError("Invalid hot-ranking range")

        def fetch(adapter):
            items = adapter.hot(range)[offset:offset + size]
            return {
                "hotTopics": [topic(value) for value in items],
                "nextFrom": offset + len(items),
            }

        return self._read(
            lambda session: fetch(Cc98ForumAdapter(session)),
            webvpn_mode,
        )

    def new(self, offset=0, size=20, webvpn_mode=None):
        self._page(offset, size)
        topics = self._read(
            lambda session: Cc98ForumAdapter(
                session
            ).new_topics(offset=offset, size=size),
            webvpn_mode,
        )
        return {
            "nextFrom": offset + len(topics),
            "topics": topics,
        }

    def boards(self, webvpn_mode=None):
        return self._read(
            lambda session: Cc98ForumAdapter(session).boards(),
            webvpn_mode,
        )

    def board(
        self,
        id,
        best=False,
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        self._page(offset, size)
        board_id = identifier(id)
        topics = self._read(
            lambda session: Cc98ForumAdapter(
                session
            ).board_topics(
                board_id,
                best=best,
                offset=offset,
                size=size,
            ),
            webvpn_mode,
        )
        return {
            "nextFrom": offset + len(topics),
            "topics": topics,
        }

    def user(
        self,
        id=None,
        name=None,
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        self._page(offset, size)
        if (id is None) == (name is None):
            raise InputError(
                "Provide exactly one of user id or name"
            )
        user_id = identifier(id) if id is not None else None
        user = self._read(
            lambda session: Cc98ForumAdapter(session).user(
                user_id=user_id, name=name
            ),
            webvpn_mode,
        )
        stable_user = {
            key: user.get(key)
            for key in (
                "id",
                "name",
                "introduction",
                "postCount",
                "fanCount",
                "registerTime",
                "lastLogOnTime",
            )
        }
        try:
            recent = self._read(
                lambda session: Cc98ForumAdapter(
                    session
                ).recent_topics(
                    user["id"], offset=offset, size=size
                ),
                webvpn_mode,
            )
        except Exception:
            return {
                "user": stable_user,
                "warnings": [
                    "Unable to load the user's recent topics; "
                    "retry later"
                ],
            }
        return {
            "user": stable_user,
            "nextFrom": offset + len(recent),
            "recentTopics": recent,
        }
