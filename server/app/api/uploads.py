from fastapi import APIRouter, Depends

from app.core import storage
from app.core.capture_images import lock_image
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.schemas import UploadRequest, UploadResponse

router = APIRouter(prefix="/uploads", tags=["uploads"])


@router.post("", response_model=UploadResponse)
async def create_upload(
    body: UploadRequest,
    user: CurrentUser = Depends(get_current_user),
    _db=Depends(get_db, scope="function"),
):
    """Return a presigned PUT URL; the client uploads bytes directly, then references
    `object_key` on the lead. The key is minted
    server-side namespaced by the caller ('<user_id>/<uuid>.<ext>') so it binds to its
    owner (B1)."""
    object_key = storage.new_object_key(user.id, body.ext)
    await lock_image(_db, object_key)
    result = storage.presign_put(object_key, body.content_type)
    return UploadResponse(**result)
