const std = @import("std");
const core = @import("core.zig");
const Core = core.Core;
const Handle = core.Handle;
const testing = std.testing;

fn key_for(value: u8) core.Key {
    return @splat('a' + value);
}
fn digest_for(value: u8) core.Digest {
    return @splat(value);
}

// This checker derives ownership and charges independently from the records.
// It never uses the implementation's accounting helpers as the expected result.
fn audit(state: *const Core) !void {
    var reserved: u64 = 0;
    var stored: u64 = 0;
    for (state.entries, 0..) |entry, slot| {
        var readers: u32 = 0;
        var writers: u32 = 0;
        for (state.reads) |reader| {
            if (reader.active and reader.entry.slot == slot) {
                try testing.expectEqual(entry.generation, reader.entry.generation);
                readers += 1;
            }
        }
        for (state.uploads) |upload| {
            if (upload.state != .free and upload.entry.slot == slot) {
                try testing.expectEqual(entry.generation, upload.entry.generation);
                try testing.expect(upload.written_bytes <= entry.body_bytes);
                writers += 1;
            }
        }
        try testing.expectEqual(entry.reader_count, readers);
        try testing.expectEqual(@as(u32, if (entry.state == .private) 1 else 0), writers);
        switch (entry.state) {
            .free => try testing.expectEqual(@as(u32, 0), readers),
            .private => reserved += entry.body_bytes + 48,
            .live, .retired, .garbage => stored += entry.body_bytes + 48,
        }
        if (entry.state == .live) {
            for (state.entries[slot + 1 ..]) |other| {
                try testing.expect(other.state != .live or !std.mem.eql(u8, &entry.key, &other.key));
            }
        }
    }
    try testing.expectEqual(reserved, state.reserved_bytes);
    try testing.expectEqual(stored, state.stored_bytes);
    try testing.expect(reserved + stored <= state.disk_bytes_max);
}

fn publish(state: *Core, key: core.Key, bytes: u64, digest: core.Digest) !void {
    const upload = try state.begin_upload(key, bytes);
    _ = try state.wrote(upload, 0, bytes);
    try state.seal(upload, digest);
    try state.start_publish(upload);
    try state.published(upload);
}

pub const DebugStage = enum { reservation_released, slot_reused, stale_rejected, complete };
pub const DebugResult = struct {
    schema_version: u32 = 1,
    stage: DebugStage,
    cancelled: Core.Snapshot,
    reused: ?Handle = null,
    stale_accepted: ?bool = null,
    final: Core.Snapshot,
};

pub fn debug_flow(allocator: std.mem.Allocator, stop_after: DebugStage) !DebugResult {
    var state = try Core.init(allocator, .{ .disk_bytes_max = 1024, .entries_max = 4, .uploads_max = 1, .readers_max = 2 });
    defer state.deinit(allocator);
    const old = try state.begin_upload(key_for(0), 10);
    _ = try state.wrote(old, 0, 3);
    const garbage = try state.cancel(old, false);
    const cancelled = state.inspect(0);
    try testing.expectEqual(@as(u64, 0), cancelled.reserved_bytes);
    try testing.expectEqual(@as(u64, 58), cancelled.stored_bytes);
    if (stop_after == .reservation_released) return .{ .stage = stop_after, .cancelled = cancelled, .final = cancelled };
    const reused = try state.begin_upload(key_for(1), 20);
    try testing.expectEqual(old.slot, reused.slot);
    try testing.expect(old.generation != reused.generation);
    if (stop_after == .slot_reused) return .{ .stage = stop_after, .cancelled = cancelled, .reused = reused, .final = state.inspect(0) };
    const before_entries = try allocator.dupe(core.Entry, state.entries);
    defer allocator.free(before_entries);
    const before_uploads = try allocator.dupe(core.Upload, state.uploads);
    defer allocator.free(before_uploads);
    const before_reads = try allocator.dupe(core.Read, state.reads);
    defer allocator.free(before_reads);
    const before_state = state;
    _ = state.inspect(0);
    _ = state.inspect(std.math.maxInt(u32));
    try testing.expectEqualDeep(before_state, state);
    try testing.expectEqualDeep(before_entries, state.entries);
    try testing.expectEqualDeep(before_uploads, state.uploads);
    try testing.expectEqualDeep(before_reads, state.reads);
    const stale_accepted = try state.wrote(old, 3, 7);
    try testing.expect(!stale_accepted);
    try testing.expectEqual(@as(u64, 0), state.upload_for(reused).?.written_bytes);
    if (stop_after == .stale_rejected) return .{ .stage = stop_after, .cancelled = cancelled, .reused = reused, .stale_accepted = stale_accepted, .final = state.inspect(0) };
    // Only the simulated I/O completion fence permits physical reclamation.
    try state.reaped(garbage);
    _ = try state.wrote(reused, 0, 20);
    try state.seal(reused, digest_for(1));
    try state.start_publish(reused);
    try state.published(reused);
    try audit(&state);
    return .{ .stage = .complete, .cancelled = cancelled, .reused = reused, .stale_accepted = stale_accepted, .final = state.inspect(0) };
}

const Value = struct { version: u64, body_bytes: u64 };
const Pending = struct {
    upload: Handle,
    entry: Handle,
    key_index: u8,
    value: Value,
    written_bytes: u64 = 0,
    phase: enum { writing, sealed, publishing, cancelled } = .writing,
    io_pending: bool = false,
    chunk_bytes: u64 = 0,
};
const Pinned = struct { reader: Handle, entry: Handle, key_index: u8, value: Value };
pub const SemanticCoverage = struct {
    cancel_with_pending_io: u32 = 0,
    stale_completion_after_reuse: u32 = 0,
    failed_publication: u32 = 0,
    replacement_with_pinned_reader: u32 = 0,
    metadata_exhaustion: u32 = 0,
    failed_write_after_partial: u32 = 0,
};
pub const RunResult = struct { signature: u64, events: u32, coverage: u16, published_count: u32, semantic_coverage: SemanticCoverage };
pub const model_config: core.Config = .{ .disk_bytes_max = 512, .entries_max = 4, .uploads_max = 2, .readers_max = 2 };

fn value_digest(value: Value) core.Digest {
    var result: core.Digest = @splat(0);
    std.mem.writeInt(u64, result[0..8], value.version, .little);
    return result;
}

// Independent model: complete files by key, private I/O records, and pinned values.
// It has no metadata free list, generations, eviction cursor or production counters.
// One scheduled event may issue I/O, complete it, cancel, inspect, or crash.
pub fn run(allocator: std.mem.Allocator, seed: u64, steps: u32) !RunResult {
    var state = try Core.init(allocator, model_config);
    defer state.deinit(allocator);
    var random = std.Random.DefaultPrng.init(seed);
    var disk: [8]?Value = @splat(null);
    var pending: [4]?Pending = @splat(null);
    var pinned: [2]?Pinned = @splat(null);
    var signature = std.hash.Wyhash.init(seed);
    var coverage: u16 = 0;
    var published_count: u32 = 0;
    var semantic_coverage: SemanticCoverage = .{};
    // A specified initial store guarantees read/eviction exploration even when
    // a fault-heavy prefix interrupts every new upload.
    for (0..2) |index| {
        const value: Value = .{ .version = index + 1, .body_bytes = 32 };
        disk[index] = value;
        try publish(&state, key_for(@intCast(index)), value.body_bytes, value_digest(value));
    }
    for (0..steps) |event| {
        // Bias toward two hot keys and longer reads to exercise replacement,
        // rather than depending on rare uniform-key collisions.
        var key_index = random.random().uintLessThan(u8, 8);
        if (random.random().boolean()) key_index %= 2;
        const transfer_index = random.random().uintLessThan(u8, 4);
        const read_index = random.random().uintLessThan(u8, 2);
        var operation = random.random().uintLessThan(u8, 13);
        const healthy_window = event % 512 >= 128;
        if (healthy_window and (operation == 3 or operation == 6 or operation == 10)) operation = 2;
        switch (operation) {
            0 => if (pending[transfer_index] == null) {
                const value: Value = .{ .version = event + 3, .body_bytes = 1 + random.random().uintLessThan(u64, 64) };
                const admitted = state.begin_upload(key_for(key_index), value.body_bytes);
                if (admitted) |upload| {
                    pending[transfer_index] = .{ .upload = upload, .entry = state.upload_for(upload).?.entry, .key_index = key_index, .value = value };
                    coverage |= 1 << 0;
                } else |failure| switch (failure) {
                    error.MetadataFull => semantic_coverage.metadata_exhaustion += 1,
                    error.Busy, error.Capacity, error.UploadsFull => {},
                    else => return failure,
                }
            },
            1 => if (pending[transfer_index]) |*request| {
                if (request.phase == .writing and !request.io_pending and request.written_bytes < request.value.body_bytes) {
                    request.chunk_bytes = @min(17, request.value.body_bytes - request.written_bytes);
                    request.io_pending = true;
                    coverage |= 1 << 1;
                }
            },
            2 => if (pending[transfer_index]) |*request| {
                if (request.io_pending) {
                    if (request.phase == .publishing) {
                        // Atomic rename and its metadata completion are one owner
                        // boundary. Crash windows are tested separately below.
                        for (pinned) |reader| if (reader) |pin| {
                            if (pin.key_index == request.key_index) semantic_coverage.replacement_with_pinned_reader += 1;
                        };
                        disk[request.key_index] = request.value;
                        try state.published(request.upload);
                        pending[transfer_index] = null;
                        published_count += 1;
                    } else {
                        const current = state.uploads[request.upload.slot];
                        if (request.phase == .cancelled and current.state != .free and current.generation != request.upload.generation)
                            semantic_coverage.stale_completion_after_reuse += 1;
                        const accepted = try state.wrote(request.upload, request.written_bytes, request.chunk_bytes);
                        try testing.expectEqual(request.phase != .cancelled, accepted);
                        if (accepted) {
                            try testing.expect(!(try state.wrote(request.upload, request.written_bytes, request.chunk_bytes)));
                            request.written_bytes += request.chunk_bytes;
                        }
                        request.io_pending = false;
                    }
                    coverage |= 1 << 2;
                }
            },
            3 => if (pending[transfer_index]) |*request| {
                // Disk-full/failed write or failed rename. Existing complete value
                // remains unchanged. No cleanup fence until the I/O is resolved.
                if (request.phase != .cancelled and request.io_pending) {
                    if (request.phase == .publishing) semantic_coverage.failed_publication += 1;
                    if (request.phase == .writing and request.written_bytes > 0) semantic_coverage.failed_write_after_partial += 1;
                    _ = try state.cancel(request.upload, request.phase == .publishing);
                    request.phase = .cancelled;
                    request.io_pending = false;
                    coverage |= 1 << 3;
                }
            },
            4 => if (pending[transfer_index]) |*request| {
                if (request.phase == .writing and !request.io_pending and request.written_bytes == request.value.body_bytes) {
                    try state.seal(request.upload, value_digest(request.value));
                    request.phase = .sealed;
                    coverage |= 1 << 4;
                }
            },
            5 => if (pending[transfer_index]) |*request| {
                if (request.phase == .sealed) {
                    try state.start_publish(request.upload);
                    request.phase = .publishing;
                    request.io_pending = true;
                    coverage |= 1 << 5;
                }
            },
            6 => if (pending[transfer_index]) |*request| {
                if (request.phase == .publishing) {
                    try testing.expectError(error.State, state.cancel(request.upload, false));
                } else if (request.phase != .cancelled) {
                    if (request.io_pending) semantic_coverage.cancel_with_pending_io += 1;
                    _ = try state.cancel(request.upload, false);
                    request.phase = .cancelled;
                    coverage |= 1 << 6;
                }
            },
            7 => if (pinned[read_index] == null) {
                const reader = try state.begin_read(key_for(key_index));
                try testing.expectEqual(disk[key_index] != null, reader != null);
                if (reader) |handle| pinned[read_index] = .{ .reader = handle, .entry = state.reads[handle.slot].entry, .key_index = key_index, .value = disk[key_index].? };
                coverage |= 1 << 7;
            },
            8 => if (pinned[read_index]) |reader| {
                if (event % 4 == 0) {
                    try state.end_read(reader.reader);
                    pinned[read_index] = null;
                    coverage |= 1 << 8;
                }
            },
            9 => if (state.eviction_candidate(3)) |victim| {
                // Observe the chosen key, but check selection against the model's
                // pinned values rather than trusting production reader_count.
                const selected = state.entries[victim.slot].key[0] - 'a';
                const value = disk[selected] orelse return error.EvictedMissingValue;
                for (pinned) |reader| if (reader) |pin| try testing.expect(pin.value.version != value.version);
                try state.evicted(victim);
                disk[selected] = null;
                coverage |= 1 << 9;
            },
            10 => {
                // Restart infrequently enough to permit healthy transfer progress.
                if (event % 127 == 0) {
                    state.deinit(allocator);
                    state = try Core.init(allocator, model_config);
                    pending = @splat(null);
                    pinned = @splat(null);
                    for (disk, 0..) |stored, index| {
                        if (stored) |value| try publish(&state, key_for(@intCast(index)), value.body_bytes, value_digest(value));
                    }
                    coverage |= 1 << 10;
                }
            },
            11 => if (pending[transfer_index]) |request| {
                if (request.phase == .cancelled and !request.io_pending) {
                    try state.reaped(request.entry);
                    pending[transfer_index] = null;
                    coverage |= 1 << 11;
                }
            },
            12 => {
                const captured = state.inspect(random.random().uintLessThan(u32, 16));
                try testing.expectEqual(state.event_position, captured.event_position);
                coverage |= 1 << 12;
            },
            else => unreachable,
        }
        try audit(&state);
        var expected_reserved: u64 = 0;
        var expected_stored: u64 = 0;
        for (pending) |request| if (request) |private| {
            if (private.phase == .cancelled) {
                try testing.expectEqual(null, state.upload_for(private.upload));
                expected_stored += private.value.body_bytes + 48;
            } else {
                const upload = state.upload_for(private.upload) orelse return error.MissingUploadOwner;
                try testing.expectEqual(private.entry, upload.entry);
                try testing.expectEqual(private.written_bytes, upload.written_bytes);
                try testing.expectEqual(private.value.body_bytes, state.entries[private.entry.slot].body_bytes);
                try testing.expectEqual(key_for(private.key_index), state.entries[private.entry.slot].key);
                expected_reserved += private.value.body_bytes + 48;
            }
        };
        for (state.reads, 0..) |reader, slot| {
            if (!reader.active) continue;
            var owner_count: u32 = 0;
            for (pinned) |pin| if (pin) |owner| {
                if (owner.reader.slot == slot and owner.reader.generation == reader.generation) owner_count += 1;
            };
            try testing.expectEqual(@as(u32, 1), owner_count);
        }
        for (disk, 0..) |expected, index| {
            const found = state.lookup(key_for(@intCast(index)));
            try testing.expectEqual(expected != null, found != null);
            if (expected) |value| {
                try testing.expectEqual(value_digest(value), state.entries[found.?.slot].digest);
                try testing.expectEqual(value.body_bytes, state.entries[found.?.slot].body_bytes);
                expected_stored += value.body_bytes + 48;
                signature.update(&value_digest(value));
            } else signature.update(&digest_for(0));
        }
        for (pinned, 0..) |reader, index| if (reader) |pin| {
            const actual = state.reads[pin.reader.slot];
            try testing.expect(actual.active);
            try testing.expectEqual(pin.reader.generation, actual.generation);
            try testing.expectEqual(pin.entry, actual.entry);
            const entry = state.entries[actual.entry.slot];
            try testing.expectEqual(key_for(pin.key_index), entry.key);
            try testing.expectEqual(value_digest(pin.value), entry.digest);
            try testing.expectEqual(pin.value.body_bytes, entry.body_bytes);
            const still_linked = if (disk[pin.key_index]) |value| value.version == pin.value.version else false;
            var already_counted = false;
            for (pinned[0..index]) |previous| if (previous) |other| {
                if (other.value.version == pin.value.version) already_counted = true;
            };
            if (!still_linked and !already_counted) expected_stored += pin.value.body_bytes + 48;
        };
        try testing.expectEqual(expected_reserved, state.reserved_bytes);
        try testing.expectEqual(expected_stored, state.stored_bytes);
    }
    return .{ .signature = signature.final(), .events = steps, .coverage = coverage, .published_count = published_count, .semantic_coverage = semantic_coverage };
}

test "sim: cancel, inspect, stale completion and exact replay" {
    const first = try debug_flow(testing.allocator, .complete);
    const second = try debug_flow(testing.allocator, .complete);
    try testing.expectEqualDeep(first, second);
    var buffer: [1024]u8 = undefined;
    const snapshot = try @import("stdx.zig").json_encode(&buffer, .{
        .schema_version = 1,
        .cancelled = .{
            .event_position = first.cancelled.event_position,
            .reserved_bytes = first.cancelled.reserved_bytes,
            .stored_bytes = first.cancelled.stored_bytes,
        },
        .reused_generation = first.reused.?.generation,
        .stale_accepted = first.stale_accepted,
        .complete = .{
            .event_position = first.final.event_position,
            .reserved_bytes = first.final.reserved_bytes,
            .stored_bytes = first.final.stored_bytes,
            .stale_count = first.final.stale_count,
        },
    });
    try testing.expectEqualStrings(std.mem.trimEnd(u8, @embedFile("snapshots/cancel_reuse.json"), "\n"), snapshot);
}

test "sim: interleaved I/O faults, lockstep values and independent ownership accounting" {
    var coverage: u16 = 0;
    var published_count: u32 = 0;
    var semantic_coverage: SemanticCoverage = .{};
    for (0..32) |seed| {
        const first = try run(testing.allocator, seed, 1000);
        const second = try run(testing.allocator, seed, 1000);
        try testing.expectEqualDeep(first, second);
        coverage |= first.coverage;
        published_count += first.published_count;
        inline for (std.meta.fields(SemanticCoverage)) |field| {
            @field(semantic_coverage, field.name) += @field(first.semantic_coverage, field.name);
        }
    }
    inline for (std.meta.fields(SemanticCoverage)) |field| {
        if (@field(semantic_coverage, field.name) == 0) {
            std.debug.print("missing semantic coverage: {s}\n", .{field.name});
            return error.MissingSemanticCoverage;
        }
    }
    try testing.expectEqual(@as(u16, 0x1fff), coverage);
    try testing.expect(published_count > 0);
}

test "sim: active reader pins replaced bytes and limits admission" {
    for ([_]u64{ 0, 1, 50, core.object_bytes_max }) |body_bytes| {
        const charge = body_bytes + 48;
        var state = try Core.init(testing.allocator, .{ .disk_bytes_max = 2 * charge + 24, .entries_max = 4, .uploads_max = 2, .readers_max = 1 });
        defer state.deinit(testing.allocator);
        try publish(&state, key_for(0), body_bytes, digest_for(1));
        const reader = (try state.begin_read(key_for(0))).?;
        try publish(&state, key_for(0), body_bytes, digest_for(2));
        try testing.expectEqual(2 * charge, state.stored_bytes);
        try testing.expectEqual(digest_for(1), state.entries[state.reads[reader.slot].entry.slot].digest);
        try testing.expectError(error.Capacity, state.begin_upload(key_for(1), 1));
        try state.end_read(reader);
        try testing.expectEqual(charge, state.stored_bytes);
        const next = try state.begin_upload(key_for(1), 1);
        const garbage = try state.cancel(next, false);
        try state.reaped(garbage);
        try audit(&state);
    }
}

test "sim: restart between publication stages admits only complete files" {
    // Independent modeled filesystem: private content is not in the namespace.
    // Rename is atomic. Power loss may discard either version or the entire cache.
    for (0..5) |crash_stage| {
        var state = try Core.init(testing.allocator, .{ .disk_bytes_max = 4096 });
        defer state.deinit(testing.allocator);
        var disk_value: ?u8 = 1;
        try publish(&state, key_for(0), 32, digest_for(1));
        const upload = try state.begin_upload(key_for(0), 32);
        if (crash_stage >= 1) _ = try state.wrote(upload, 0, 32);
        if (crash_stage >= 2) try state.seal(upload, digest_for(2));
        if (crash_stage >= 3) {
            try state.start_publish(upload);
            disk_value = 2; // Filesystem rename completed, reply may be lost.
        }
        if (crash_stage >= 4) try state.published(upload);
        state.deinit(testing.allocator);
        state = try Core.init(testing.allocator, .{ .disk_bytes_max = 4096 });
        try publish(&state, key_for(0), 32, digest_for(disk_value.?));
        try testing.expectEqual(digest_for(if (crash_stage < 3) 1 else 2), state.entries[state.lookup(key_for(0)).?.slot].digest);
        try audit(&state);
    }
}
