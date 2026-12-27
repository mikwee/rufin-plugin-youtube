--!strict
-- YouTube music videos for the local tracks whose `video` tag links to them.
--
-- The plugin is a service source whose catalog is the videos the helper finds in the local
-- files' tags. Every scan of that source asks the helper to read the tags again. A sync pass
-- pairs every tagged local track with its video through `rufin.library.pair_video`.

local DEFAULT_SERVER = "http://127.0.0.1:8765"
local PAGE_SIZE = 200
local AUTO_COOLDOWN = 120

local KEY_PAIRS = "paired"
local KEY_SOURCE = "source_id"
local KEY_LAST_AUTO = "last_auto"
local KEY_PENDING = "pending_refresh"
local KEY_VIDEOS = "videos"

local syncing = false

local function helper_base(): string
    local configured = rufin.settings.get("server")
    if type(configured) == "string" and configured ~= "" then
        return (string.gsub(configured, "/+$", ""))
    end
    return DEFAULT_SERVER
end

local function quality_setting(): string
    local value = rufin.settings.get("quality")
    if
        value == "best"
        or value == "single"
        or value == "1080"
        or value == "720"
        or value == "480"
        or value == "360"
    then
        return value :: string
    end
    return "best"
end

local function is_video_id(text: string): boolean
    return #text == 11 and string.match(text, "^[A-Za-z0-9_%-]+$") ~= nil
end

local function decode_component(text: string): string
    if not string.find(text, "%", 1, true) then
        return text
    end
    local parts: { string } = {}
    local index = 1
    while index <= #text do
        if string.byte(text, index) == 37 and index + 2 <= #text then
            local value = tonumber(string.sub(text, index + 1, index + 2), 16)
            if value ~= nil then
                table.insert(parts, string.char(value))
                index += 3
                continue
            end
        end
        table.insert(parts, string.sub(text, index, index))
        index += 1
    end
    return table.concat(parts)
end

--- The source ID and video ID of a catalog URI of this plugin's service, or nil.
local function service_video_of(row_id: string): (string?, string?)
    local source_encoded, object_encoded = string.match(row_id, "^rufin:source/track/([^/]+)/([^/]+)$")
    if source_encoded == nil or object_encoded == nil then
        return nil, nil
    end
    local source_id = decode_component(source_encoded)
    local object = decode_component(object_encoded)
    local video_id = string.match(object, "^service:track:(.+)$")
    if video_id == nil or not is_video_id(video_id) then
        return nil, nil
    end
    return source_id, video_id
end

local function call_helper(path: string, body: any?, timeout: number?): any
    local base = helper_base()
    local request: any = {
        url = base .. path,
        method = if body ~= nil then "POST" else "GET",
        timeout = timeout or 30,
    }
    if body ~= nil then
        request.body = rufin.json.encode(body)
        request.headers = { ["Content-Type"] = "application/json" }
    end
    local ok, answer = pcall(rufin.http.request, request)
    if not ok then
        error(
            "YouTube helper at "
                .. base
                .. " did not answer ("
                .. tostring(answer)
                .. "). Start helper/rufin_youtube_helper.py.",
            0
        )
    end
    local response = answer :: any
    local decoded_ok, decoded = pcall(rufin.json.decode, response.body)
    if response.status ~= 200 then
        local message = response.body
        if decoded_ok and type(decoded) == "table" and type((decoded :: any).error) == "string" then
            message = (decoded :: any).error
        end
        error("YouTube helper: " .. tostring(message), 0)
    end
    if not decoded_ok then
        error("YouTube helper sent an answer that cannot be read", 0)
    end
    return decoded
end

local function all_tracks(): { any }
    local tracks: { any } = {}
    local offset = 0
    while true do
        local page = rufin.library.list({ kind = "tracks", limit = 256, offset = offset })
        local rows = page.rows
        if #rows == 0 then
            break
        end
        for _, row in rows do
            table.insert(tracks, row)
        end
        offset += #rows
        if offset >= page.total then
            break
        end
    end
    return tracks
end

local function all_sources(): { { id: string, name: string } }
    local ok, list = pcall(rufin.library.sources)
    if not ok or type(list) ~= "table" then
        return {}
    end
    return list :: { { id: string, name: string } }
end

local function local_track_ids(rows: { any }): { string }
    local ids: { string } = {}
    local seen: { [string]: boolean } = {}
    for _, row in rows do
        local any_row = row :: any
        if
            any_row.kind == "track"
            and type(any_row.id) == "string"
            and string.sub(any_row.id, 1, 5) == "file:"
            and not seen[any_row.id]
        then
            seen[any_row.id] = true
            table.insert(ids, any_row.id)
        end
    end
    return ids
end

local function read_pairs(): { [string]: string }
    local result: { [string]: string } = {}
    local stored = rufin.storage.get(KEY_PAIRS)
    if type(stored) == "table" then
        for key, value in (stored :: { [any]: any }) do
            if type(key) == "string" and type(value) == "string" then
                result[key] = value
            end
        end
    end
    return result
end

local function stored_source_id(): string?
    local value = rufin.storage.get(KEY_SOURCE)
    if type(value) == "string" and value ~= "" then
        return value
    end
    return nil
end

local function cached_videos(): { any }
    local cached = rufin.storage.get(KEY_VIDEOS)
    if type(cached) == "table" then
        return cached :: { any }
    end
    return {}
end

local function remember_videos(answer: any): any
    if type(answer) == "table" and type((answer :: any).videos) == "table" then
        rufin.storage.set({ key = KEY_VIDEOS, value = (answer :: any).videos })
    end
    return answer
end

--- Asks the helper to read the `video` tag of these local files and remembers the videos.
local function scan_tags(local_ids: { string }): any
    if #local_ids == 0 then
        return { ok = true, changed = false, files = {}, videos = cached_videos(), scanned = 0 }
    end
    return remember_videos(call_helper("/tags", { files = local_ids }, 240))
end

--- Asks the helper to read its known files again, for when another source is selected in
-- Rufin and `library.list` lists no local tracks.
local function rescan_cached(): any
    return remember_videos(call_helper("/rescan", {}, 240))
end

--- The videos from the helper, falling back to the last known list when it is stopped.
local function fetch_videos(): { any }
    local ok, answer = pcall(call_helper, "/videos", nil, 15)
    if ok and type(answer) == "table" then
        local videos = (answer :: any).videos
        if type(videos) == "table" then
            rufin.storage.set({ key = KEY_VIDEOS, value = videos })
            return videos :: { any }
        end
    end
    local cached = rufin.storage.get(KEY_VIDEOS)
    if type(cached) == "table" then
        return cached :: { any }
    end
    if not ok then
        error(answer, 0)
    end
    return {}
end

--- Reads the tags from the library's local files when Local is selected, or from the
-- helper's known files otherwise, and answers what the helper found.
local function scan_library_tags(): any
    local local_ids = local_track_ids(all_tracks())
    local answer = if #local_ids > 0 then scan_tags(local_ids) else rescan_cached()
    if type(answer) == "table" and type((answer :: any).videos) == "table" then
        return answer
    end
    return { videos = cached_videos() }
end

local function to_service_track(video: any): any
    local id = tostring(video.id)
    local title = if type(video.title) == "string" then video.title else ""
    if title == "" then
        title = "YouTube " .. id
    end
    local artist = if type(video.artist) == "string" then video.artist else ""
    if artist == "" then
        artist = "YouTube"
    end
    local duration = tonumber(video.duration) or 0
    local track: any = {
        id = id,
        title = title,
        artists = { { name = artist } },
        duration = duration,
        track = 0,
        disc = 0,
        cover = "https://i.ytimg.com/vi/" .. id .. "/hqdefault.jpg",
        video = true,
    }
    local album = video.album
    if type(album) == "string" and album ~= "" then
        track.album = { name = album }
    end
    return track
end

local function library(page: any): any
    local videos: { any }
    if page == nil or page.cursor == nil then
        -- A source scan starts here: read the tags of the files in the library now, so
        -- adding the source or refreshing it picks up newly tagged tracks in one pass.
        local scanned, answer = pcall(scan_library_tags)
        if scanned and type(answer) == "table" and type((answer :: any).videos) == "table" then
            videos = (answer :: any).videos
        else
            videos = fetch_videos()
        end
    else
        videos = fetch_videos()
    end
    local start = 1
    if page ~= nil and page.cursor ~= nil then
        start = tonumber(page.cursor) or 1
    end
    local tracks: { any } = {}
    local stop = math.min(#videos, start + PAGE_SIZE - 1)
    for index = start, stop do
        table.insert(tracks, to_service_track(videos[index]))
    end
    local result: any = { tracks = tracks }
    if stop < #videos then
        result.cursor = tostring(stop + 1)
    end
    return result
end

local function find(query: any): any
    local videos = cached_videos()
    local needle = string.lower(query.query or "")
    local matches: { any } = {}
    for _, video in videos do
        if needle == "" then
            table.insert(matches, video)
        else
            local haystack = string.lower(
                tostring(video.title or "")
                    .. " "
                    .. tostring(video.artist or "")
                    .. " "
                    .. tostring(video.album or "")
                    .. " "
                    .. tostring(video.id or "")
            )
            if string.find(haystack, needle, 1, true) ~= nil then
                table.insert(matches, video)
            end
        end
    end
    local found: any = {}
    local more: { tracks: boolean?, albums: boolean?, artists: boolean? } = {}
    if query.tracks ~= nil then
        local offset = tonumber(query.tracks) or 0
        local limit = tonumber(query.limit) or 20
        local tracks: { any } = {}
        local last = math.min(#matches, offset + limit)
        for index = offset + 1, last do
            table.insert(tracks, to_service_track(matches[index]))
        end
        found.tracks = tracks
        more.tracks = last < #matches
    end
    found.more = more
    return found
end

local function album(_id: string): any
    return nil
end

local function artist(_id: string): any
    return nil
end

local function video_title(video_id: string): string
    for _, video in cached_videos() do
        if tostring(video.id) == video_id then
            local title = video.title
            if type(title) == "string" and title ~= "" then
                return title
            end
        end
    end
    return video_id
end

local function stream(id: string): any
    local quality = quality_setting()
    local encoded_id = rufin.text.url_encode(id)
    local encoded_quality = rufin.text.url_encode(quality)
    local query = "id=" .. encoded_id .. "&q=" .. encoded_quality
    local base = helper_base()

    local ready = false
    local status_ok, status = pcall(call_helper, "/status?" .. query, nil, 15)
    if status_ok and type(status) == "table" and (status :: any).ready == true then
        ready = true
    end

    if not ready then
        local title = video_title(id)
        local loading = "Loading video “" .. title .. "”…"
        if quality ~= "single" then
            loading = "Loading video “" .. title .. "” (the first play downloads and merges it)…"
        end
        rufin.notice.show(loading)
        call_helper("/prepare/start?" .. query, {}, 30)
        local last_shown = rufin.time.now()
        while not ready do
            rufin.time.sleep(0.5)
            local answer = call_helper("/status?" .. query, nil, 15)
            if type(answer) == "table" then
                local state = answer :: any
                if state.ready == true then
                    ready = true
                    break
                end
                if type(state.error) == "string" and state.error ~= "" then
                    error("YouTube helper: " .. state.error, 0)
                end
                if state.pending == false then
                    -- The helper may have restarted while this playback was waiting.
                    call_helper("/prepare/start?" .. query, {}, 30)
                end
            end
            local now = rufin.time.now()
            if now - last_shown >= 2 then
                rufin.notice.show(loading)
                last_shown = now
            end
        end
    end

    return {
        url = base .. "/stream?" .. query,
        expires = 3600,
    }
end

--- The catalog URI of one of this service's tracks. Building it directly means pairing does
-- not depend on which source is selected: `library.list` only lists the selected source's
-- tracks.
local function video_track_uri(source_id: string, video_id: string): string
    return "rufin:source/track/"
        .. rufin.text.url_encode(source_id)
        .. "/"
        .. rufin.text.url_encode("service:track:" .. video_id)
end

--- The video tracks of this service that are already in the catalog, by video ID.
local function existing_video_rows(source_id: string, videos: { any }): { [string]: string }
    local found: { [string]: string } = {}
    for _, video in videos do
        local video_id = video.id
        if type(video_id) == "string" and is_video_id(video_id) and found[video_id] == nil then
            local uri = video_track_uri(source_id, video_id)
            if rufin.library.track(uri) ~= nil then
                found[video_id] = uri
            end
        end
    end
    return found
end

local function detect_source_from_rows(rows: { any }): string?
    for _, row in rows do
        local row_id = (row :: any).id
        if type(row_id) == "string" then
            local source_id = service_video_of(row_id)
            if source_id ~= nil then
                return source_id
            end
        end
    end
    return nil
end

local function resolve_source(rows: { any }): string?
    local sources = all_sources()
    if #sources == 0 then
        return nil
    end
    local exists: { [string]: boolean } = {}
    for _, source in sources do
        exists[source.id] = true
    end
    local from_rows = detect_source_from_rows(rows)
    if from_rows ~= nil and exists[from_rows] then
        rufin.storage.set({ key = KEY_SOURCE, value = from_rows })
        return from_rows
    end
    local stored = stored_source_id()
    if stored ~= nil and exists[stored] then
        return stored
    end
    for _, source in sources do
        if source.name == "YouTube" then
            return source.id
        end
    end
    return nil
end

local function set_last_auto()
    rufin.storage.set({ key = KEY_LAST_AUTO, value = rufin.time.now() })
end

--- Pairs the tagged local tracks with the video tracks already in this source's catalog.
-- It deliberately does not refresh the source itself: Rufin runs a source refresh by calling
-- this plugin's `library()` on the same Luau instance, which cannot happen while a plugin call
-- is still waiting for that refresh.
local function do_sync(force: boolean): (string, boolean)
    local rows = all_tracks()
    local local_ids = local_track_ids(rows)
    local source_id = resolve_source(rows)
    if source_id == nil then
        local scanned = if #local_ids > 0 then scan_tags(local_ids) else rescan_cached()
        local ready = 0
        if type(scanned) == "table" and type((scanned :: any).videos) == "table" then
            ready = #(scanned :: any).videos
        end
        error(
            string.format(
                "Add the YouTube source first (Add Source → YouTube). %d tagged videos are ready and load with the source.",
                ready
            ),
            0
        )
    end

    local answer = if #local_ids > 0 then scan_tags(local_ids) else rescan_cached()
    local videos: { any } = {}
    if type(answer) == "table" and type((answer :: any).videos) == "table" then
        videos = (answer :: any).videos
    end
    local files: { [string]: string } = {}
    if type(answer) == "table" and type((answer :: any).files) == "table" then
        for key, value in ((answer :: any).files :: { [any]: any }) do
            if type(key) == "string" and type(value) == "string" then
                files[key] = value
            end
        end
    end

    local existing = existing_video_rows(source_id, videos)
    local new_videos = 0
    for _, video in videos do
        local video_id = video.id
        if type(video_id) == "string" and existing[video_id] == nil then
            new_videos += 1
        end
    end

    local previous = read_pairs()
    local paired = 0
    local failed = 0
    local unresolved = 0
    for local_id, video_id in files do
        if force or previous[local_id] ~= video_id then
            local video_row_id = existing[video_id]
            if video_row_id == nil then
                unresolved += 1
            else
                local ok, pair_error = pcall(rufin.library.pair_video, ({
                    track = local_id,
                    video = video_row_id,
                } :: any))
                if ok then
                    previous[local_id] = video_id
                    paired += 1
                else
                    failed += 1
                    rufin.log.warn("YouTube: could not pair " .. local_id .. ": " .. tostring(pair_error))
                end
            end
        end
    end
    rufin.storage.set({ key = KEY_PAIRS, value = previous })

    local tagged = 0
    for _ in pairs(files) do
        tagged += 1
    end
    local needs_refresh = new_videos > 0 or unresolved > 0
    rufin.storage.set({ key = KEY_PENDING, value = needs_refresh })

    local scanned_count = #local_ids
    if scanned_count == 0 and type(answer) == "table" then
        scanned_count = tonumber((answer :: any).scanned) or 0
    end
    local message = string.format(
        "YouTube: scanned %d local tracks, %d tagged, paired %d",
        scanned_count,
        tagged,
        paired
    )
    if scanned_count == 0 and tagged == 0 then
        message ..= ". Select Local and press Pair tagged videos once so the helper can read your files"
    end
    if new_videos > 0 then
        message ..= string.format(
            ", %d new videos need a resync (select YouTube, then Resync Library / F5)",
            new_videos
        )
    end
    if unresolved > 0 then
        message ..= string.format(", %d waiting for the source", unresolved)
    end
    if failed > 0 then
        message ..= string.format(", %d failed (see log)", failed)
    end
    return message .. ".", needs_refresh
end

local function has_source(): boolean
    local stored = stored_source_id()
    for _, source in all_sources() do
        if source.name == "YouTube" or source.id == stored then
            return true
        end
    end
    return false
end

local function auto_sync()
    if syncing or not has_source() then
        return
    end
    local pending = rufin.storage.get(KEY_PENDING) == true
    local now = rufin.time.now()
    if not pending then
        local last = rufin.storage.get(KEY_LAST_AUTO)
        if type(last) == "number" and now - last < AUTO_COOLDOWN then
            return
        end
    end
    if pending then
        rufin.storage.set({ key = KEY_PENDING, value = false })
    end
    set_last_auto()
    syncing = true
    local ok, result, needs_refresh = pcall(do_sync, false)
    syncing = false
    if not ok then
        rufin.log.warn("YouTube: automatic pairing failed: " .. tostring(result))
    elseif needs_refresh == true and not pending then
        rufin.notice.show("New tagged videos are waiting; select YouTube and press Resync Library (F5) to load them.")
    end
end

local function manual_sync(force: boolean): string
    if syncing then
        return "YouTube: a pairing run is already in progress."
    end
    set_last_auto()
    syncing = true
    local ok, result = pcall(do_sync, force)
    syncing = false
    if ok then
        return tostring(result)
    end
    local message = "YouTube: " .. tostring(result)
    rufin.log.warn(message)
    return message
end

local function sync_now(): string
    return manual_sync(false)
end

local function sync_all(): string
    return manual_sync(true)
end

local function check_helper(): string
    local base = helper_base()
    local ok, answer = pcall(call_helper, "/health", nil, 10)
    if not ok then
        return "YouTube helper at "
            .. base
            .. " is not reachable. Start helper/rufin_youtube_helper.py."
    end
    local health = answer :: any
    local known = tonumber(health.videos) or 0
    local message = string.format(
        "YouTube helper at %s is ready: %d videos known",
        base,
        known
    )
    if health.mutagen == false then
        message ..= ", but Python module mutagen is missing"
    end
    return message .. "."
end

local function library_changed(): ()
    auto_sync()
end

local function timer_sync(_timer: { due: number }): ()
    auto_sync()
end

return {
    library = library,
    find = find,
    album = album,
    artist = artist,
    stream = stream,
    sync_now = sync_now,
    sync_all = sync_all,
    check_helper = check_helper,
    library_changed = library_changed,
    timer_sync = timer_sync,
}
