const std = @import("std");
const core = @import("core.zig");
pub const c = @cImport({
    // Zig calls libc directly. Glibc's C-only fortify inline wrappers cannot be
    // translated by Zig 0.16.0. This does not disable Zig's ReleaseSafe checks.
    @cUndef("_FORTIFY_SOURCE");
    @cDefine("_FORTIFY_SOURCE", "0");
    @cInclude("sys/types.h");
    @cInclude("sys/stat.h");
    @cInclude("sys/file.h");
    @cInclude("sys/socket.h");
    @cInclude("netinet/in.h");
    @cInclude("arpa/inet.h");
    @cInclude("fcntl.h");
    @cInclude("unistd.h");
    @cInclude("poll.h");
    @cInclude("dirent.h");
    @cInclude("signal.h");
    @cInclude("stdio.h");
    @cInclude("time.h");
});
pub const Sha256 = std.crypto.hash.sha2.Sha256;
pub const FileError = error{ Io, Corrupt, DirectoryNotOwned, RecoveryLimit };
pub const transfer_bytes = 64 * 1024;
const magic = "STUVA001";

pub fn write_all(fd: c_int, bytes: []const u8) FileError!void {
    var offset: usize = 0;
    while (offset < bytes.len) {
        const count = c.write(fd, bytes.ptr + offset, bytes.len - offset);
        if (count <= 0) return error.Io;
        offset += @intCast(count);
    }
}

pub fn key_name(key: core.Key, buffer: *[65]u8) [:0]const u8 {
    if (key[0] == '.') return "probe";
    buffer[0..64].* = key;
    buffer[64] = 0;
    return buffer[0..64 :0];
}

pub fn private_name(handle: core.Handle, buffer: *[80]u8) [:0]const u8 {
    return std.fmt.bufPrintZ(buffer, ".upload-{d}-{d}", .{ handle.slot, handle.generation }) catch unreachable;
}

pub fn header(body_bytes: u64, digest: core.Digest) [48]u8 {
    var result: [48]u8 = undefined;
    result[0..8].* = magic.*;
    std.mem.writeInt(u64, result[8..16], body_bytes, .little);
    result[16..48].* = digest;
    return result;
}

pub fn read_header(fd: c_int) FileError!struct { body_bytes: u64, digest: core.Digest } {
    var bytes: [48]u8 = undefined;
    const count = c.pread(fd, &bytes, bytes.len, 0);
    if (count != bytes.len or !std.mem.eql(u8, bytes[0..8], magic)) return error.Corrupt;
    const body_bytes = std.mem.readInt(u64, bytes[8..16], .little);
    var stat: c.struct_stat = undefined;
    if (c.fstat(fd, &stat) != 0) return error.Io;
    if (body_bytes > core.object_bytes_max or stat.st_size != body_bytes + 48) return error.Corrupt;
    if ((stat.st_mode & c.S_IFMT) != c.S_IFREG) return error.Corrupt;
    return .{ .body_bytes = body_bytes, .digest = bytes[16..48].* };
}

fn next_directory_entry(directory: *c.DIR) !?*c.struct_dirent {
    std.c._errno().* = 0;
    const entry = c.readdir(directory);
    if (entry == null and std.c._errno().* != 0) return error.Io;
    return entry;
}

pub const Files = struct {
    root: c_int,

    pub fn open(path: [:0]const u8) !Files {
        const root = c.open(path, c.O_RDONLY | c.O_DIRECTORY | c.O_NOFOLLOW | c.O_CLOEXEC, @as(c_uint, 0));
        if (root < 0) return error.Io;
        errdefer _ = c.close(root);
        if (c.flock(root, c.LOCK_EX | c.LOCK_NB) != 0) return error.Io;
        // First use is allowed only in an empty, explicitly supplied directory.
        const marker = c.openat(root, ".stuva-prototype", c.O_RDONLY | c.O_NOFOLLOW | c.O_CLOEXEC, @as(c_uint, 0));
        if (marker >= 0) {
            _ = c.close(marker);
        } else {
            const duplicate = c.dup(root);
            if (duplicate < 0) return error.Io;
            const directory = c.fdopendir(duplicate) orelse {
                _ = c.close(duplicate);
                return error.Io;
            };
            defer _ = c.closedir(directory);
            while (try next_directory_entry(directory)) |entry| {
                const name = std.mem.span(@as([*:0]const u8, @ptrCast(&entry.*.d_name)));
                if (!std.mem.eql(u8, name, ".") and !std.mem.eql(u8, name, "..")) return error.DirectoryNotOwned;
            }
            const created = c.openat(root, ".stuva-prototype", c.O_WRONLY | c.O_CREAT | c.O_EXCL | c.O_NOFOLLOW | c.O_CLOEXEC, @as(c_uint, 0o600));
            if (created < 0) return error.Io;
            _ = c.close(created);
        }
        return .{ .root = root };
    }

    pub fn close(self: Files) void {
        _ = c.close(self.root);
    }

    pub fn create(self: Files, handle: core.Handle) !c_int {
        var buffer: [80]u8 = undefined;
        const fd = c.openat(self.root, private_name(handle, &buffer), c.O_WRONLY | c.O_CREAT | c.O_EXCL | c.O_NOFOLLOW | c.O_CLOEXEC, @as(c_uint, 0o600));
        if (fd < 0) return error.Io;
        // Transfer ownership before the first fallible write. The caller's cleanup
        // record remains charged even when initial envelope creation fails.
        return fd;
    }

    pub fn remove_private(self: Files, handle: core.Handle) !void {
        var buffer: [80]u8 = undefined;
        const result = c.unlinkat(self.root, private_name(handle, &buffer), 0);
        if (result != 0 and std.c.errno(result) != .NOENT) return error.Io;
    }

    pub fn publish(self: Files, fd: c_int, handle: core.Handle, entry: core.Entry) !void {
        if (c.lseek(fd, 0, c.SEEK_SET) != 0) return error.Io;
        try write_all(fd, &header(entry.body_bytes, entry.digest));
        var private_buffer: [80]u8 = undefined;
        var key_buffer: [65]u8 = undefined;
        // No fsync: acknowledgment promises complete publication, not power-loss durability.
        if (c.renameat(self.root, private_name(handle, &private_buffer), self.root, key_name(entry.key, &key_buffer)) != 0) return error.Io;
    }

    pub fn open_read(self: Files, key: core.Key) !c_int {
        var buffer: [65]u8 = undefined;
        const fd = c.openat(self.root, key_name(key, &buffer), c.O_RDONLY | c.O_NOFOLLOW | c.O_CLOEXEC, @as(c_uint, 0));
        if (fd < 0) return error.Io;
        return fd;
    }

    pub fn evict(self: Files, key: core.Key) !void {
        var buffer: [65]u8 = undefined;
        if (c.unlinkat(self.root, key_name(key, &buffer), 0) != 0) return error.Io;
    }

    pub fn recover(self: Files, state: *core.Core) !void {
        // openat creates a separate directory offset from ownership validation.
        const duplicate = c.openat(self.root, ".", c.O_RDONLY | c.O_DIRECTORY | c.O_CLOEXEC, @as(c_uint, 0));
        if (duplicate < 0) return error.Io;
        const directory = c.fdopendir(duplicate) orelse {
            _ = c.close(duplicate);
            return error.Io;
        };
        defer _ = c.closedir(directory);
        var count: usize = 0;
        var bytes: [transfer_bytes]u8 = undefined;
        while (try next_directory_entry(directory)) |entry| {
            count += 1;
            if (count > state.entries.len * 2 + state.uploads.len + 3) return error.RecoveryLimit;
            const name = std.mem.span(@as([*:0]const u8, @ptrCast(&entry.*.d_name)));
            if (std.mem.eql(u8, name, ".") or std.mem.eql(u8, name, "..") or std.mem.eql(u8, name, ".stuva-prototype")) continue;
            if (std.mem.startsWith(u8, name, ".upload-")) {
                if (c.unlinkat(self.root, name, 0) != 0) return error.Io;
                continue;
            }
            var key: core.Key = @splat(0);
            if (std.mem.eql(u8, name, "probe")) {
                key[0] = '.';
            } else {
                if (name.len != 64) return error.DirectoryNotOwned;
                for (name) |byte| if (!std.ascii.isHex(byte) or std.ascii.isUpper(byte)) return error.DirectoryNotOwned;
                key = name[0..64].*;
            }
            const fd = try self.open_read(key);
            defer _ = c.close(fd);
            const stored = read_header(fd) catch |err| {
                if (err == error.Io) return err;
                try self.evict(key);
                continue;
            };
            var hasher = Sha256.init(.{});
            var offset: u64 = 0;
            while (offset < stored.body_bytes) {
                const wanted = @min(bytes.len, stored.body_bytes - offset);
                const got = c.pread(fd, &bytes, wanted, @intCast(48 + offset));
                if (got <= 0) return error.Io;
                hasher.update(bytes[0..@intCast(got)]);
                offset += @intCast(got);
            }
            if (!std.mem.eql(u8, &hasher.finalResult(), &stored.digest)) {
                try self.evict(key);
                continue;
            }
            // Recovery uses the same admission and publication accounting, only after
            // validating the real complete file. Excess storage is safely evicted.
            const upload = state.begin_upload(key, stored.body_bytes) catch {
                try self.evict(key);
                continue;
            };
            _ = try state.wrote(upload, 0, stored.body_bytes);
            try state.seal(upload, stored.digest);
            try state.start_publish(upload);
            try state.published(upload);
        }
    }
};
