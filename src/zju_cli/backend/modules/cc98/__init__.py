"""CC98 site package."""
from .adapter import (
    API,
    CLIENT_ID,
    CLIENT_SECRET,
    TOKEN,
    Cc98HttpClient,
    Client,
    identifier,
    network_error,
)
from .autosign import (
    Cc98AutosignAdapter,
    Cc98AutosignService,
    SIGNIN_PATH,
)
from .download import (
    Cc98DownloadAdapter,
    Cc98DownloadService,
    download,
    safe_name,
)
from .forum import (
    Cc98ForumAdapter,
    Cc98ForumService,
    post,
    topic,
    ubb_to_text,
)
from .module import (
    Cc98Module,
    board,
    boards,
    hot,
    image,
    new,
    posts,
    register_commands,
    search,
    status,
    user,
)


__all__ = [
    "API",
    "CLIENT_ID",
    "CLIENT_SECRET",
    "TOKEN",
    "Cc98DownloadAdapter",
    "Cc98DownloadService",
    "Cc98ForumAdapter",
    "Cc98ForumService",
    "Cc98HttpClient",
    "Cc98Module",
    "Cc98AutosignAdapter",
    "Cc98AutosignService",
    "Client",
    "board",
    "boards",
    "download",
    "hot",
    "identifier",
    "image",
    "network_error",
    "new",
    "post",
    "posts",
    "register_commands",
    "safe_name",
    "SIGNIN_PATH",
    "search",
    "status",
    "topic",
    "ubb_to_text",
    "user",
]
