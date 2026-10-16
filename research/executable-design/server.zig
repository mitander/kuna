const std = @import("std");
const core = @import("core.zig");
const files = @import("files.zig");
const protocol = @import("protocol.zig");
const stdx = @import("stdx.zig");
const c = files.c;
const connection_count = 16;
const timeout_ms = 10_000;

const Connection = struct {
    socket: c_int = -1,
    file: c_int = -1,
    phase: enum { headers, upload, verify, send, response } = .headers,
    upload: ?core.Handle = null,
    reader: ?core.Handle = null,
    private_entry: ?core.Handle = null,
    header: [protocol.header_bytes_max]u8 = undefined,
    header_used: usize = 0,
    buffer: [files.transfer_bytes]u8 = undefined,
    buffered: usize = 0,
    sent: usize = 0,
    offset_bytes: u64 = 0,
    expected_bytes: u64 = 0,
    digest: core.Digest = @splat(0),
    hasher: files.Sha256 = files.Sha256.init(.{}),
    deadline_ms: i64 = 0,
};

fn now_ms() i64 {
    var value: c.struct_timespec = undefined;
    if (c.clock_gettime(c.CLOCK_MONOTONIC, &value) != 0) return 0;
    return @intCast(value.tv_sec * 1000 + @divTrunc(value.tv_nsec, 1_000_000));
}

const Server = struct {
    state: core.Core,
    storage: files.Files,
    meter: *@import("allocation_meter.zig").Meter,
    connections: [connection_count]Connection = @splat(.{}),
    cleanup_cursor: usize = 0,
    event_position: u64 = 0,
    io_failure_count: u64 = 0,
    last_io_failure: ?[]const u8 = null,

    fn record_io_failure(self: *Server, failure: anyerror) void {
        self.io_failure_count +|= 1;
        self.last_io_failure = @errorName(failure);
    }

    fn close_connection(self: *Server, connection: *Connection) !void {
        if (connection.file >= 0) {
            _ = c.close(connection.file);
            connection.file = -1;
        }
        if (connection.upload) |upload| {
            if (self.state.upload_for(upload) != null) {
                _ = try self.state.cancel(upload, false);
                // The core garbage entry, not the connection, owns cleanup retries.
                // There are no outstanding disk calls in this synchronous adapter.
            }
        }
        if (connection.reader) |reader| try self.state.end_read(reader);
        if (connection.socket >= 0) _ = c.close(connection.socket);
        connection.* = .{};
    }

    fn cleanup_step(self: *Server) !void {
        for (0..@min(16, self.state.entries.len)) |_| {
            const slot = self.cleanup_cursor;
            self.cleanup_cursor = (slot + 1) % self.state.entries.len;
            const entry = self.state.entries[slot];
            if (entry.state != .garbage) continue;
            const handle: core.Handle = .{ .slot = @intCast(slot), .generation = entry.generation };
            self.storage.remove_private(handle) catch |failure| {
                self.record_io_failure(failure);
                return;
            };
            try self.state.reaped(handle);
            return;
        }
    }

    fn respond(connection: *Connection, status: u16, body: []const u8, content_type: []const u8) !void {
        const head = try std.fmt.bufPrint(&connection.buffer, "HTTP/1.1 {d} Result\r\nContent-Length: {d}\r\nContent-Type: {s}\r\nConnection: close\r\n\r\n", .{ status, body.len, content_type });
        if (head.len + body.len > connection.buffer.len) return error.ResponseTooLarge;
        @memcpy(connection.buffer[head.len..][0..body.len], body);
        connection.buffered = head.len + body.len;
        connection.sent = 0;
        connection.phase = .response;
    }

    fn admit(self: *Server, key: core.Key, length: u64) !core.Handle {
        // At most one victim and one fixed-pool scan per request. Failure is visible,
        // rather than an unbounded eviction loop in a request's latency path.
        return self.state.begin_upload(key, length) catch |failure| {
            if (failure != error.Capacity and failure != error.MetadataFull) return failure;
            // A partial scan repeatedly rejects sparse stores despite an eligible
            // victim. Scan the fixed pool once, but perform at most one unlink.
            if (self.state.eviction_candidate(@intCast(self.state.entries.len))) |victim| {
                self.storage.evict(self.state.entries[victim.slot].key) catch |io_failure| {
                    self.record_io_failure(io_failure);
                    return io_failure;
                };
                try self.state.evicted(victim);
            }
            return self.state.begin_upload(key, length);
        };
    }

    fn request(self: *Server, connection: *Connection, head_bytes: usize) !void {
        const head = protocol.parse(connection.header[0..head_bytes]) catch {
            try respond(connection, 400, "invalid request\n", "text/plain");
            return;
        };
        const selected = protocol.route(head.target) catch {
            try respond(connection, 404, "not found\n", "text/plain");
            return;
        };
        const body_bytes = head.content_length orelse 0;
        switch (selected) {
            .inspection => |slot| {
                if (head.method != .GET or body_bytes != 0) return respond(connection, 405, "", "text/plain");
                const snapshot = self.state.inspect(slot);
                const ConnectionView = struct { slot: u32, phase: []const u8, upload: ?core.Handle, reader: ?core.Handle, transferred_bytes: u64, deadline_ms: i64 };
                var connections: [connection_count]?ConnectionView = @splat(null);
                for (&self.connections, 0..) |*active, slot_index| {
                    if (active.socket >= 0) connections[slot_index] = .{
                        .slot = @intCast(slot_index),
                        .phase = @tagName(active.phase),
                        .upload = active.upload,
                        .reader = active.reader,
                        .transferred_bytes = active.offset_bytes,
                        .deadline_ms = active.deadline_ms,
                    };
                }
                var output: [16 * 1024]u8 = undefined;
                const body = try stdx.json_encode(&output, .{
                    .schema_version = 1,
                    .process_id = c.getpid(),
                    .adapter_event_position = self.event_position,
                    .core = snapshot,
                    .connections = connections,
                    .file_io_queue_depth = 0,
                    .io_failure_count = self.io_failure_count,
                    .last_io_failure = self.last_io_failure,
                    .application_allocations = self.meter.allocation_count,
                    .application_allocated_bytes = self.meter.allocated_bytes,
                    .file_io_concurrency_max = 1,
                });
                return respond(connection, 200, body, "application/json");
            },
            .collection => {
                if (body_bytes > 1024) return respond(connection, 413, "", "text/plain");
                if (body_bytes > connection.header.len - head_bytes) return respond(connection, 431, "", "text/plain");
                // Drain the bounded XML body before closing, including when TCP
                // delivered headers and body in separate packets.
                if (connection.header_used - head_bytes < body_bytes) return;
                switch (head.method) {
                    .MKCOL => return respond(connection, 405, "", "text/plain"),
                    .PROPFIND => {
                        var output: [512]u8 = undefined;
                        const xml = try std.fmt.bufPrint(&output, "<?xml version=\"1.0\"?><d:multistatus xmlns:d=\"DAV:\"><d:response><d:href>{s}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype><d:getlastmodified>Thu, 01 Jan 1970 00:00:00 GMT</d:getlastmodified></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>", .{head.target});
                        return respond(connection, 207, xml, "application/xml");
                    },
                    else => return respond(connection, 405, "", "text/plain"),
                }
            },
            .object => |key| switch (head.method) {
                .PUT => {
                    if (head.content_length == null) return respond(connection, 411, "", "text/plain");
                    const upload = self.admit(key, body_bytes) catch |failure| {
                        const status: u16 = switch (failure) {
                            error.Oversize => 413,
                            error.Busy => 409,
                            else => 507,
                        };
                        return respond(connection, status, "upload rejected\n", "text/plain");
                    };
                    connection.upload = upload;
                    const entry_handle = self.state.upload_for(upload).?.entry;
                    connection.file = self.storage.create(entry_handle) catch |failure| {
                        self.record_io_failure(failure);
                        _ = try self.state.cancel(upload, false);
                        connection.upload = null;
                        return respond(connection, 507, "file creation failed\n", "text/plain");
                    };
                    connection.private_entry = entry_handle;
                    try files.write_all(connection.file, &files.header(0, @splat(0)));
                    connection.expected_bytes = body_bytes;
                    connection.phase = .upload;
                    const initial = connection.header[head_bytes..connection.header_used];
                    if (initial.len > body_bytes) return error.Length;
                    try self.write_chunk(connection, initial);
                },
                .GET => {
                    if (body_bytes != 0) return respond(connection, 400, "", "text/plain");
                    const reader = self.state.begin_read(key) catch return respond(connection, 503, "", "text/plain");
                    if (reader == null) return respond(connection, 404, "", "text/plain");
                    connection.reader = reader;
                    connection.file = self.storage.open_read(key) catch |failure| {
                        self.record_io_failure(failure);
                        return respond(connection, 500, "read failed\n", "text/plain");
                    };
                    const stored = files.read_header(connection.file) catch |failure| {
                        self.record_io_failure(failure);
                        return respond(connection, 500, "corrupt object\n", "text/plain");
                    };
                    const entry = self.state.entries[self.state.reads[reader.?.slot].entry.slot];
                    if (stored.body_bytes != entry.body_bytes or !std.mem.eql(u8, &stored.digest, &entry.digest)) {
                        self.record_io_failure(error.MetadataMismatch);
                        return respond(connection, 500, "corrupt metadata\n", "text/plain");
                    }
                    connection.expected_bytes = stored.body_bytes;
                    connection.digest = stored.digest;
                    connection.phase = .verify;
                },
                else => return respond(connection, 405, "", "text/plain"),
            },
        }
    }

    fn write_chunk(self: *Server, connection: *Connection, bytes: []const u8) !void {
        try files.write_all(connection.file, bytes);
        connection.hasher.update(bytes);
        _ = try self.state.wrote(connection.upload.?, connection.offset_bytes, bytes.len);
        connection.offset_bytes += bytes.len;
        if (connection.offset_bytes != connection.expected_bytes) return;
        const upload = connection.upload.?;
        try self.state.seal(upload, connection.hasher.finalResult());
        try self.state.start_publish(upload);
        const entry = self.state.entries[connection.private_entry.?.slot];
        self.storage.publish(connection.file, connection.private_entry.?, entry) catch |failure| {
            self.record_io_failure(failure);
            _ = try self.state.cancel(upload, true);
            _ = c.close(connection.file);
            connection.file = -1;
            connection.upload = null;
            connection.private_entry = null;
            return respond(connection, 507, "publication failed\n", "text/plain");
        };
        _ = c.close(connection.file);
        connection.file = -1;
        try self.state.published(upload);
        connection.upload = null;
        connection.private_entry = null;
        try respond(connection, 201, "", "text/plain");
    }

    fn step(self: *Server, connection: *Connection, events: c_short) !bool {
        self.event_position +|= 1;
        switch (connection.phase) {
            .headers => {
                if (events & c.POLLIN == 0) return true;
                const got = c.recv(connection.socket, connection.header[connection.header_used..].ptr, connection.header.len - connection.header_used, 0);
                if (got <= 0) return false;
                connection.header_used += @intCast(got);
                if (std.mem.indexOf(u8, connection.header[0..connection.header_used], "\r\n\r\n")) |end| {
                    try self.request(connection, end + 4);
                } else if (connection.header_used == connection.header.len) try respond(connection, 431, "", "text/plain");
            },
            .upload => {
                if (events & c.POLLIN == 0) return true;
                const wanted = @min(connection.buffer.len, connection.expected_bytes - connection.offset_bytes);
                const got = c.recv(connection.socket, &connection.buffer, wanted, 0);
                if (got <= 0) return false;
                try self.write_chunk(connection, connection.buffer[0..@intCast(got)]);
            },
            .verify => {
                const wanted = @min(connection.buffer.len, connection.expected_bytes - connection.offset_bytes);
                if (wanted > 0) {
                    const got = c.pread(connection.file, &connection.buffer, wanted, @intCast(48 + connection.offset_bytes));
                    if (got <= 0) return error.Io;
                    connection.hasher.update(connection.buffer[0..@intCast(got)]);
                    connection.offset_bytes += @intCast(got);
                }
                if (connection.offset_bytes == connection.expected_bytes) {
                    if (!std.mem.eql(u8, &connection.hasher.finalResult(), &connection.digest)) {
                        self.record_io_failure(error.ChecksumMismatch);
                        try respond(connection, 500, "checksum mismatch\n", "text/plain");
                        return true;
                    }
                    const head = try std.fmt.bufPrint(&connection.buffer, "HTTP/1.1 200 OK\r\nContent-Length: {d}\r\nConnection: close\r\n\r\n", .{connection.expected_bytes});
                    connection.buffered = head.len;
                    connection.sent = 0;
                    connection.offset_bytes = 0;
                    connection.phase = .send;
                }
            },
            .send, .response => {
                if (events & c.POLLOUT == 0) return true;
                if (connection.sent < connection.buffered) {
                    const sent = c.send(connection.socket, connection.buffer[connection.sent..connection.buffered].ptr, connection.buffered - connection.sent, 0);
                    if (sent <= 0) return false;
                    connection.sent += @intCast(sent);
                    return true;
                }
                if (connection.phase == .response or connection.offset_bytes == connection.expected_bytes) return false;
                const wanted = @min(connection.buffer.len, connection.expected_bytes - connection.offset_bytes);
                const got = c.pread(connection.file, &connection.buffer, wanted, @intCast(48 + connection.offset_bytes));
                if (got <= 0) {
                    self.record_io_failure(if (got == 0) error.UnexpectedEof else error.Io);
                    return false;
                }
                connection.buffered = @intCast(got);
                connection.sent = 0;
                connection.offset_bytes += @intCast(got);
            },
        }
        return true;
    }
};

fn ignore_pipe(_: c_int) callconv(.c) void {}

pub fn main(init: std.process.Init) !void {
    var args = std.process.Args.Iterator.init(init.minimal.args);
    _ = args.next();
    const root = args.next() orelse return error.ExpectedStorageDirectory;
    const port = try std.fmt.parseInt(u16, args.next() orelse return error.ExpectedPort, 10);
    const disk_bytes_max = try std.fmt.parseInt(u64, args.next() orelse "1073741824", 10);
    if (args.next() != null) return error.UnexpectedArgument;
    _ = c.signal(c.SIGPIPE, ignore_pipe);
    var meter: @import("allocation_meter.zig").Meter = .{ .backing = init.gpa };
    const allocator = meter.allocator();
    const server = try allocator.create(Server);
    defer allocator.destroy(server);
    server.* = .{ .state = try core.Core.init(allocator, .{ .disk_bytes_max = disk_bytes_max }), .storage = try files.Files.open(root), .meter = &meter };
    defer server.state.deinit(allocator);
    defer server.storage.close();
    try server.storage.recover(&server.state);
    const listener = c.socket(c.AF_INET, c.SOCK_STREAM, 0);
    if (listener < 0) return error.Socket;
    defer _ = c.close(listener);
    const yes: c_int = 1;
    _ = c.setsockopt(listener, c.SOL_SOCKET, c.SO_REUSEADDR, &yes, @sizeOf(c_int));
    var address = std.mem.zeroes(c.struct_sockaddr_in);
    address.sin_family = c.AF_INET;
    address.sin_port = std.mem.nativeToBig(u16, port);
    address.sin_addr.s_addr = std.mem.nativeToBig(u32, 0x7f000001);
    if (c.bind(listener, @ptrCast(&address), @sizeOf(@TypeOf(address))) != 0 or c.listen(listener, connection_count) != 0) return error.Listen;
    _ = c.fcntl(listener, c.F_SETFL, @as(c_int, c.O_NONBLOCK));
    std.debug.print("listening 127.0.0.1:{d}, application_bytes={d}\n", .{ port, @sizeOf(Server) + server.state.entries.len * @sizeOf(core.Entry) + server.state.uploads.len * @sizeOf(core.Upload) + server.state.reads.len * @sizeOf(core.Read) });
    while (true) {
        var polls: [connection_count + 1]c.struct_pollfd = undefined;
        polls[0] = .{ .fd = listener, .events = c.POLLIN, .revents = 0 };
        var verifying = false;
        for (&server.connections, 1..) |*connection, index| {
            const output = connection.phase == .response or connection.phase == .send;
            polls[index] = .{ .fd = connection.socket, .events = if (output) c.POLLOUT else c.POLLIN, .revents = 0 };
            if (connection.socket >= 0 and connection.phase == .verify) verifying = true;
        }
        if (c.poll(&polls, polls.len, if (verifying) 0 else 100) < 0) continue;
        if (polls[0].revents & c.POLLIN != 0) {
            const socket = c.accept(listener, null, null);
            if (socket >= 0) {
                _ = c.fcntl(socket, c.F_SETFL, @as(c_int, c.O_NONBLOCK));
                var admitted = false;
                for (&server.connections) |*connection| {
                    if (connection.socket >= 0) continue;
                    connection.* = .{ .socket = socket, .deadline_ms = now_ms() + timeout_ms };
                    admitted = true;
                    break;
                }
                if (!admitted) _ = c.close(socket);
            }
        }
        for (&server.connections, 1..) |*connection, index| {
            if (connection.socket < 0) continue;
            const events = polls[index].revents;
            const keep = if (now_ms() >= connection.deadline_ms or events & (c.POLLERR | c.POLLNVAL) != 0) false else server.step(connection, events) catch |failure| failed: {
                server.record_io_failure(failure);
                break :failed false;
            };
            if (!keep or (events & c.POLLHUP != 0 and events & c.POLLIN == 0)) try server.close_connection(connection);
        }
        try server.cleanup_step();
    }
}
