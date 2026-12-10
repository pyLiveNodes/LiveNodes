
def parse_location(location):
    """Split a compute_on location into (host, process, thread).

    Formats:
    - ``"thread"``, ``"process:thread"``: on the starting machine / any host (no host part: ``host == ''``)
    - ``"host@process:thread"`` (also ``"host@"``, ``"host@thread"``): pinned to a host, see
      docs/advanced/distributed_hosts.md. ``host`` may be a name, an address, ``address:port`` or ``local``.
    - legacy ``"host:port:process:thread"``: host is ``"host:port"``
    """
    location = location or ''
    host = ''
    if '@' in location:
        host, location = location.split('@', 1)
        host = host.strip()
    splits = location.split(':')
    if not host and len(splits) > 2:
        host = ':'.join(splits[:-2])
        splits = splits[-2:]
    thread = splits[-1]
    process = splits[-2] if len(splits) >= 2 else ''
    return host, process, thread


def local_location(location):
    """The location without its host part ("process:thread")."""
    _, process, thread = parse_location(location)
    return f"{process}:{thread}"
