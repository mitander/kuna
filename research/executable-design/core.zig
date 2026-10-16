const std = @import("std");

pub const Key = [64]u8;
pub const Digest = [32]u8;
pub const envelope_bytes = 48;
pub const object_bytes_max = 64 * 1024 * 1024;
pub const Handle = struct { slot: u32, generation: u64 };
pub const RequestId = enum(u64) { _ };
pub const EntryState = enum { free, private, live, retired, garbage };
pub const UploadState = enum { free, receiving, ready, publishing };
pub const Failure = error{ Busy, Capacity, MetadataFull, UploadsFull, ReadersFull, Oversize, Stale, Length, State, Exhausted };

pub const Entry = struct {
    generation: u64 = 0,
    state: EntryState = .free,
    key: Key = @splat(0),
    body_bytes: u64 = 0,
    digest: Digest = @splat(0),
    reader_count: u32 = 0,
};
pub const Upload = struct {
    generation: u64 = 0,
    state: UploadState = .free,
    request_id: RequestId = @enumFromInt(0),
    entry: Handle = .{ .slot = 0, .generation = 0 },
    written_bytes: u64 = 0,
};
pub const Read = struct {
    generation: u64 = 0,
    active: bool = false,
    request_id: RequestId = @enumFromInt(0),
    entry: Handle = .{ .slot = 0, .generation = 0 },
};
pub const Config = struct {
    disk_bytes_max: u64,
    entries_max: u32 = 256,
    uploads_max: u32 = 16,
    readers_max: u32 = 16,
};

/// The caller serializes all transitions. Only init/deinit allocate or free memory.
/// No function performs I/O. OS resources belong to adapters until their completion
/// fence, not to request slots.
pub const Core = struct {
    entries: []Entry,
    uploads: []Upload,
    reads: []Read,
    disk_bytes_max: u64,
    event_position: u64 = 0,
    request_sequence: u64 = 0,
    eviction_cursor: u32 = 0,
    reserved_bytes: u64 = 0,
    stored_bytes: u64 = 0,
    admission_rejection_count: u64 = 0,
    stale_count: u64 = 0,
    last_admission_failure: ?Failure = null,

    pub fn init(allocator: std.mem.Allocator, config: Config) !Core {
        if (config.entries_max == 0 or config.uploads_max == 0 or config.readers_max == 0 or
            config.disk_bytes_max < envelope_bytes) return error.InvalidConfig;
        const entries = try allocator.alloc(Entry, config.entries_max);
        errdefer allocator.free(entries);
        const uploads = try allocator.alloc(Upload, config.uploads_max);
        errdefer allocator.free(uploads);
        const reads = try allocator.alloc(Read, config.readers_max);
        @memset(entries, .{});
        @memset(uploads, .{});
        @memset(reads, .{});
        return .{ .entries = entries, .uploads = uploads, .reads = reads, .disk_bytes_max = config.disk_bytes_max };
    }

    pub fn deinit(self: *Core, allocator: std.mem.Allocator) void {
        allocator.free(self.entries);
        allocator.free(self.uploads);
        allocator.free(self.reads);
    }

    fn reject(self: *Core, failure: Failure) Failure {
        // Count attempts, including failures followed by a successful eviction retry.
        self.admission_rejection_count +|= 1;
        self.last_admission_failure = failure;
        return failure;
    }

    fn advance(self: *Core) void {
        self.event_position +|= 1;
    }

    pub fn lookup(self: *const Core, key: Key) ?Handle {
        for (self.entries, 0..) |entry, slot| {
            if (entry.state == .live and std.mem.eql(u8, &entry.key, &key))
                return .{ .slot = @intCast(slot), .generation = entry.generation };
        }
        return null;
    }

    pub fn begin_upload(self: *Core, key: Key, body_bytes: u64) Failure!Handle {
        self.advance();
        if (body_bytes > object_bytes_max) return self.reject(error.Oversize);
        for (self.entries) |entry| {
            if (entry.state == .private and std.mem.eql(u8, &entry.key, &key)) return self.reject(error.Busy);
        }
        const charge = body_bytes + envelope_bytes;
        if (charge > self.disk_bytes_max - self.reserved_bytes - self.stored_bytes) return self.reject(error.Capacity);
        var entry_slot: ?u32 = null;
        for (self.entries, 0..) |entry, slot| {
            if (entry.state == .free and entry.generation != std.math.maxInt(u64)) {
                entry_slot = @intCast(slot);
                break;
            }
        }
        const slot = entry_slot orelse return self.reject(error.MetadataFull);
        for (self.uploads, 0..) |*upload, upload_slot| {
            if (upload.state != .free or upload.generation == std.math.maxInt(u64)) continue;
            if (self.request_sequence == std.math.maxInt(u64)) return self.reject(error.Exhausted);
            self.request_sequence += 1;
            const entry = &self.entries[slot];
            entry.* = .{ .generation = entry.generation + 1, .state = .private, .key = key, .body_bytes = body_bytes };
            upload.* = .{
                .generation = upload.generation + 1,
                .state = .receiving,
                .request_id = @enumFromInt(self.request_sequence),
                .entry = .{ .slot = slot, .generation = entry.generation },
            };
            self.reserved_bytes += charge;
            return .{ .slot = @intCast(upload_slot), .generation = upload.generation };
        }
        return self.reject(error.UploadsFull);
    }

    pub fn upload_for(self: *Core, handle: Handle) ?*Upload {
        if (handle.slot >= self.uploads.len) return null;
        const upload = &self.uploads[handle.slot];
        if (upload.state == .free or upload.generation != handle.generation) return null;
        return upload;
    }

    /// Duplicate/late notifications are ignored. The offset identifies one sequential chunk.
    pub fn wrote(self: *Core, handle: Handle, offset_bytes: u64, count_bytes: u64) Failure!bool {
        self.advance();
        const upload = self.upload_for(handle) orelse {
            self.stale_count +|= 1;
            return false;
        };
        if (upload.state != .receiving) return error.State;
        if (offset_bytes != upload.written_bytes) return false;
        const entry = &self.entries[upload.entry.slot];
        if (count_bytes > entry.body_bytes - upload.written_bytes) return error.Length;
        upload.written_bytes += count_bytes;
        return true;
    }

    pub fn seal(self: *Core, handle: Handle, digest: Digest) Failure!void {
        self.advance();
        const upload = self.upload_for(handle) orelse return error.Stale;
        if (upload.state != .receiving) return error.State;
        const entry = &self.entries[upload.entry.slot];
        if (upload.written_bytes != entry.body_bytes) return error.Length;
        entry.digest = digest;
        upload.state = .ready;
    }

    /// After this transition, cancellation cannot race publication. The adapter must
    /// deliver its rename result even if the network request has disconnected.
    pub fn start_publish(self: *Core, handle: Handle) Failure!void {
        self.advance();
        const upload = self.upload_for(handle) orelse return error.Stale;
        if (upload.state != .ready) return error.State;
        upload.state = .publishing;
    }

    pub fn published(self: *Core, handle: Handle) Failure!void {
        self.advance();
        const upload = self.upload_for(handle) orelse return error.Stale;
        if (upload.state != .publishing) return error.State;
        const entry = &self.entries[upload.entry.slot];
        if (self.lookup(entry.key)) |old| self.retire(old);
        entry.state = .live;
        self.reserved_bytes -= entry.body_bytes + envelope_bytes;
        self.stored_bytes += entry.body_bytes + envelope_bytes;
        upload.state = .free;
    }

    /// Call only after a failed rename, or before start_publish. In-flight writes
    /// may still finish into the private file. Their entry remains charged until reap.
    pub fn cancel(self: *Core, handle: Handle, rename_failed: bool) Failure!Handle {
        self.advance();
        const upload = self.upload_for(handle) orelse return error.Stale;
        if (upload.state == .publishing and !rename_failed) return error.State;
        const entry = &self.entries[upload.entry.slot];
        entry.state = .garbage;
        const charge = entry.body_bytes + envelope_bytes;
        self.reserved_bytes -= charge;
        self.stored_bytes += charge;
        upload.state = .free;
        return upload.entry;
    }

    /// Cleanup must close/unlink only the private file identified by this generation,
    /// after all I/O touching it has completed. Never reap by a reusable request slot.
    pub fn reaped(self: *Core, handle: Handle) Failure!void {
        self.advance();
        if (handle.slot >= self.entries.len) return error.Stale;
        const entry = &self.entries[handle.slot];
        if (entry.generation != handle.generation or entry.state != .garbage) return error.Stale;
        self.stored_bytes -= entry.body_bytes + envelope_bytes;
        entry.state = .free;
    }

    pub fn begin_read(self: *Core, key: Key) Failure!?Handle {
        self.advance();
        const entry_handle = self.lookup(key) orelse return null;
        for (self.reads, 0..) |*reader, slot| {
            if (reader.active or reader.generation == std.math.maxInt(u64)) continue;
            if (self.request_sequence == std.math.maxInt(u64)) return self.reject(error.Exhausted);
            self.request_sequence += 1;
            reader.* = .{
                .generation = reader.generation + 1,
                .active = true,
                .request_id = @enumFromInt(self.request_sequence),
                .entry = entry_handle,
            };
            self.entries[entry_handle.slot].reader_count += 1;
            return .{ .slot = @intCast(slot), .generation = reader.generation };
        }
        return self.reject(error.ReadersFull);
    }

    /// The adapter opens the file before another metadata transition can retire it.
    /// Close the descriptor before ending the read, to preserve physical accounting.
    pub fn end_read(self: *Core, handle: Handle) Failure!void {
        self.advance();
        if (handle.slot >= self.reads.len) return error.Stale;
        const reader = &self.reads[handle.slot];
        if (!reader.active or reader.generation != handle.generation) return error.Stale;
        const entry = &self.entries[reader.entry.slot];
        std.debug.assert(entry.generation == reader.entry.generation);
        entry.reader_count -= 1;
        reader.active = false;
        if (entry.state == .retired and entry.reader_count == 0) self.release_entry(entry);
    }

    fn release_entry(self: *Core, entry: *Entry) void {
        self.stored_bytes -= entry.body_bytes + envelope_bytes;
        entry.state = .free;
    }

    fn retire(self: *Core, handle: Handle) void {
        const entry = &self.entries[handle.slot];
        entry.state = .retired;
        if (entry.reader_count == 0) self.release_entry(entry);
    }

    /// Select at most scan_max records. A failed unlink must leave metadata intact.
    /// The adapter serializes select/unlink/evicted, excluding replacement in between.
    pub fn eviction_candidate(self: *Core, scan_max: u32) ?Handle {
        self.advance();
        for (0..@min(scan_max, self.entries.len)) |_| {
            const slot = self.eviction_cursor;
            self.eviction_cursor = @intCast((slot + 1) % self.entries.len);
            const entry = self.entries[slot];
            if (entry.state == .live and entry.reader_count == 0)
                return .{ .slot = slot, .generation = entry.generation };
        }
        return null;
    }

    pub fn evicted(self: *Core, handle: Handle) Failure!void {
        self.advance();
        if (handle.slot >= self.entries.len) return error.Stale;
        const entry = &self.entries[handle.slot];
        if (entry.generation != handle.generation or entry.state != .live) return error.Stale;
        self.retire(handle);
    }

    pub const EntryView = struct { slot: u32, generation: u64, state: EntryState, body_bytes: u64, reader_count: u32 };
    pub const Snapshot = struct {
        schema_version: u32 = 1,
        event_position: u64,
        reserved_bytes: u64,
        stored_bytes: u64,
        disk_bytes_max: u64,
        admission_rejection_count: u64,
        stale_count: u64,
        last_admission_failure: ?[]const u8,
        uploads: [16]?Upload,
        readers: [16]?Read,
        entries: [16]?EntryView,
        next_slot: ?u32,
        transfers_truncated: bool,
    };

    /// A page examines <=16 entries and <=16 slots of each transfer kind.
    /// Keys, payloads, paths, headers and credentials never enter diagnostic output.
    pub fn inspect(self: *const Core, start_slot: u32) Snapshot {
        var result: Snapshot = .{
            .event_position = self.event_position,
            .reserved_bytes = self.reserved_bytes,
            .stored_bytes = self.stored_bytes,
            .disk_bytes_max = self.disk_bytes_max,
            .admission_rejection_count = self.admission_rejection_count,
            .stale_count = self.stale_count,
            .last_admission_failure = if (self.last_admission_failure) |failure| @errorName(failure) else null,
            .uploads = @splat(null),
            .readers = @splat(null),
            .entries = @splat(null),
            .next_slot = null,
            .transfers_truncated = self.uploads.len > 16 or self.reads.len > 16,
        };
        for (self.uploads[0..@min(16, self.uploads.len)], 0..) |upload, slot| {
            if (upload.state != .free) result.uploads[slot] = upload;
        }
        for (self.reads[0..@min(16, self.reads.len)], 0..) |reader, slot| {
            if (reader.active) result.readers[slot] = reader;
        }
        const start = @min(start_slot, self.entries.len);
        const end = @min(start + 16, self.entries.len);
        for (self.entries[start..end], start..) |entry, slot| {
            result.entries[slot - start] = .{ .slot = @intCast(slot), .generation = entry.generation, .state = entry.state, .body_bytes = entry.body_bytes, .reader_count = entry.reader_count };
        }
        if (end < self.entries.len) result.next_slot = @intCast(end);
        return result;
    }
};

const testing = std.testing;

test "unit: admission bounds and generation retirement across pool capacities" {
    for ([_]u32{ 1, 2, 4 }) |capacity| {
        var state = try Core.init(testing.allocator, .{ .disk_bytes_max = 4096, .entries_max = capacity, .uploads_max = capacity, .readers_max = 1 });
        defer state.deinit(testing.allocator);
        const first = try state.begin_upload(@splat('a'), 1);
        try testing.expectError(error.Busy, state.begin_upload(@splat('a'), 1));
        try testing.expectError(error.Oversize, state.begin_upload(@splat('j'), object_bytes_max + 1));
        for (1..capacity) |slot| _ = try state.begin_upload(@splat('a' + @as(u8, @intCast(slot))), 1);
        try testing.expectError(error.MetadataFull, state.begin_upload(@splat('j'), 1));
        const garbage = try state.cancel(first, false);
        try testing.expectError(error.MetadataFull, state.begin_upload(@splat('j'), 1));
        try state.reaped(garbage);
        state.uploads[first.slot].generation = std.math.maxInt(u64);
        try testing.expectError(error.UploadsFull, state.begin_upload(@splat('j'), 1));
        try testing.expectEqual(@as(u64, 49) * (capacity - 1), state.reserved_bytes);
        try testing.expectEqual(@as(u64, 0), state.stored_bytes);
    }
}
