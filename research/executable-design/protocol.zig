const std = @import("std");
const core = @import("core.zig");
pub const header_bytes_max = 8192;
pub const Route = union(enum) { object: core.Key, collection, inspection: u32 };

pub fn route(path: []const u8) !Route {
    if (std.mem.eql(u8, path, "/_inspect")) return .{ .inspection = 0 };
    if (std.mem.startsWith(u8, path, "/_inspect?slot=")) {
        const slot = std.fmt.parseInt(u32, path[15..], 10) catch return error.InvalidPath;
        return .{ .inspection = slot };
    }
    if (std.mem.eql(u8, path, "/rust-ci/v1/.sccache_check")) {
        var key: core.Key = @splat(0);
        key[0] = '.';
        return .{ .object = key };
    }
    if (std.mem.eql(u8, path, "/") or std.mem.eql(u8, path, "/rust-ci/") or std.mem.eql(u8, path, "/rust-ci/v1/")) return .collection;
    const prefix = "/rust-ci/v1/";
    if (!std.mem.startsWith(u8, path, prefix)) return error.InvalidPath;
    const suffix = path[prefix.len..];
    if (suffix.len == 2 or suffix.len == 4 or suffix.len == 6) {
        for (suffix, 0..) |byte, index| {
            if (index % 2 == 1) {
                if (byte != '/') return error.InvalidPath;
            } else if (!lower_hex(byte)) return error.InvalidPath;
        }
        return .collection;
    }
    if (suffix.len != 70) return error.InvalidPath;
    if (suffix[1] != '/' or suffix[3] != '/' or suffix[5] != '/') return error.InvalidPath;
    const key = suffix[6..70].*;
    for (key) |byte| if (!lower_hex(byte)) return error.InvalidPath;
    if (key[0] != suffix[0] or key[1] != suffix[2] or key[2] != suffix[4]) return error.InvalidPath;
    return .{ .object = key };
}

fn lower_hex(byte: u8) bool {
    return (byte >= '0' and byte <= '9') or (byte >= 'a' and byte <= 'f');
}

pub const Head = struct {
    method: enum { GET, PUT, MKCOL, PROPFIND, unsupported },
    target: []const u8,
    content_length: ?u64,
};

pub fn parse(bytes: []const u8) !Head {
    if (bytes.len > header_bytes_max) return error.HeadersOversize;
    const method_end = std.mem.indexOfScalar(u8, bytes, ' ') orelse return error.HttpHeadersInvalid;
    const line_end = std.mem.indexOf(u8, bytes, "\r\n") orelse return error.HttpHeadersInvalid;
    const target_end = std.mem.lastIndexOfScalar(u8, bytes[0..line_end], ' ') orelse return error.HttpHeadersInvalid;
    if (target_end <= method_end) return error.HttpHeadersInvalid;
    const Method = @FieldType(Head, "method");
    const method = std.meta.stringToEnum(Method, bytes[0..method_end]) orelse .unsupported;
    // Zig's HTTP method enum excludes WebDAV. Parse framing with a synthetic GET
    // token, then retain only scalar fields and the original borrowed target.
    var framing: [header_bytes_max + 4]u8 = undefined;
    @memcpy(framing[0..3], "GET");
    @memcpy(framing[3..][0 .. bytes.len - method_end], bytes[method_end..]);
    const head = try std.http.Server.Request.Head.parse(framing[0 .. 3 + bytes.len - method_end]);
    if (head.transfer_encoding != .none or head.transfer_compression != .identity) return error.UnsupportedFraming;
    if (head.expect != null) return error.UnsupportedExpectation;
    // Enforce a strict subset, including header syntax the standard parser leaves
    // to applications. Closing every response removes pipelining ambiguity.
    var lines = std.mem.splitSequence(u8, bytes, "\r\n");
    _ = lines.next();
    var depth_count: u32 = 0;
    while (lines.next()) |line| {
        if (line.len == 0) break;
        const colon = std.mem.indexOfScalar(u8, line, ':') orelse return error.InvalidHeader;
        for (line[0..colon]) |byte| {
            if (!std.ascii.isAlphanumeric(byte) and byte != '-') return error.InvalidHeader;
        }
        for (line[colon + 1 ..]) |byte| {
            if ((byte < 32 and byte != '\t') or byte == 127) return error.InvalidHeader;
        }
        if (std.ascii.eqlIgnoreCase(line[0..colon], "content-length")) {
            const length = std.mem.trim(u8, line[colon + 1 ..], " \t");
            if (length.len == 0) return error.InvalidContentLength;
            for (length) |byte| if (!std.ascii.isDigit(byte)) return error.InvalidContentLength;
        }
        if (std.ascii.eqlIgnoreCase(line[0..colon], "transfer-encoding")) return error.UnsupportedFraming;
        if (std.ascii.eqlIgnoreCase(line[0..colon], "depth")) {
            depth_count += 1;
            if (!std.mem.eql(u8, std.mem.trim(u8, line[colon + 1 ..], " \t"), "0")) return error.UnsupportedDepth;
        }
    }
    if (method == .PROPFIND and depth_count != 1) return error.UnsupportedDepth;
    return .{ .method = method, .target = bytes[method_end + 1 .. target_end], .content_length = head.content_length };
}

test "unit: probe, fanout, framing and traversal boundaries" {
    const testing = std.testing;
    try testing.expect((try route("/rust-ci/v1/.sccache_check")) == .object);
    try testing.expect((try route("/rust-ci/v1/a/b/c/" ++ "abc" ++ "d" ** 61)) == .object);
    try testing.expectError(error.InvalidPath, route("/rust-ci/v1/a/b/e/" ++ "abc" ++ "d" ** 61));
    try testing.expectError(error.InvalidPath, route("/rust-ci/v1/../../etc/passwd"));
    try testing.expectError(error.InvalidPath, route("/rust-ci/v1/%2e%2e/"));
    try testing.expectError(error.UnsupportedFraming, parse("PUT / HTTP/1.1\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n"));
    try testing.expectError(error.HttpHeadersInvalid, parse("PUT / HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\n"));
    try testing.expectError(error.UnsupportedDepth, parse("PROPFIND / HTTP/1.1\r\nDepth: infinity\r\n\r\n"));
    try testing.expectError(error.InvalidContentLength, parse("PUT / HTTP/1.1\r\nContent-Length: +1\r\n\r\n"));
    var random = std.Random.DefaultPrng.init(41);
    for (0..128) |_| {
        var input: [32]u8 = undefined;
        random.random().bytes(&input);
        const key = std.fmt.bytesToHex(input, .lower);
        var path: [82]u8 = undefined;
        const encoded = try std.fmt.bufPrint(&path, "/rust-ci/v1/{c}/{c}/{c}/{s}", .{ key[0], key[1], key[2], key });
        try testing.expectEqual(key, (try route(encoded)).object);
        path[12] = if (key[0] == 'a') 'b' else 'a';
        try testing.expectError(error.InvalidPath, route(&path));
    }
}
