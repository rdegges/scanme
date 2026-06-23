from fastapi import APIRouter, Depends

from app.core import storage
from app.deps import CurrentUser, get_tenant_db, require_tenant
from app.schemas import UploadRequest, UploadResponse

router = APIRouter(prefix="/uploads", tags=["uploads"])


@router.post("", response_model=UploadResponse)
async def create_upload(
    body: UploadRequest,
    user: CurrentUser = Depends(require_tenant),
    _db=Depends(get_tenant_db),
):
    """Return a presigned PUT URL; the client uploads bytes directly, then references
    `object_key` on the lead. No image bytes ever transit the API (§18)."""
    object_key = storage.new_object_key(user.tenant_id, body.ext)
    result = storage.presign_put(object_key, body.content_type)
    return UploadResponse(**result)
