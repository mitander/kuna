const std = @import("std");

pub const Replacement = struct {
    stdlib_path: []const u8,
    replacement: []const u8,
    reason: []const u8,
};

// This is the single registry. Adding a public wrapper without a declared
// replacement is a compile error, rather than an unenforced convention.
pub const replacements = [_]Replacement{.{
    .stdlib_path = "std.json.Stringify.value",
    .replacement = "json_encode",
    .reason = "diagnostic serialization must use caller-bounded storage",
}};

/// Encodes a plain diagnostic value into caller-owned storage without allocation.
/// OutputTooLarge invalidates the partial output. Never send that partial buffer.
/// Custom jsonStringify implementations are outside this allocation guarantee.
pub fn json_encode(buffer: []u8, value: anytype) error{OutputTooLarge}![]const u8 {
    var writer = std.Io.Writer.fixed(buffer);
    std.json.Stringify.value(value, .{}, &writer) catch return error.OutputTooLarge;
    return writer.buffered();
}

comptime {
    for (std.meta.declarations(@This())) |declaration| {
        if (@typeInfo(@TypeOf(@field(@This(), declaration.name))) != .@"fn") continue;
        var found = false;
        for (replacements) |rule| {
            if (std.mem.eql(u8, declaration.name, rule.replacement)) found = true;
        }
        if (!found) @compileError("public stdx function needs a replacement rule: " ++ declaration.name);
    }
    for (replacements) |rule| {
        if (!@hasDecl(@This(), rule.replacement)) @compileError("replacement function does not exist");
    }
}

test "unit: bounded JSON output across every buffer boundary" {
    const expected = "{\"value\":7}";
    var buffer: [64]u8 = undefined;
    for (0..buffer.len + 1) |capacity| {
        const actual = json_encode(buffer[0..capacity], .{ .value = @as(u32, 7) });
        if (capacity < expected.len) {
            try std.testing.expectError(error.OutputTooLarge, actual);
        } else {
            try std.testing.expectEqualStrings(expected, try actual);
        }
    }
}
