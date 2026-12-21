def media_signature_matches(content_type, prefix):
    """Validate a small prefix against the declared media type."""
    if content_type == "image/jpeg":
        return prefix.startswith(b"\xff\xd8\xff")
    if content_type == "image/png":
        return prefix.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/webp":
        return len(prefix) >= 12 and prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP"
    if content_type in {"video/mp4", "video/quicktime"}:
        if len(prefix) < 12 or prefix[4:8] != b"ftyp":
            return False
        is_quicktime = prefix[8:12] == b"qt  "
        return is_quicktime if content_type == "video/quicktime" else not is_quicktime
    return False
