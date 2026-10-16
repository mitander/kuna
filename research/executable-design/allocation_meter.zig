const std = @import("std");

// Measures application allocator calls only. Libc, TLS terminators, kernel buffers
// and stacks are outside this interface and must be measured separately.
pub const Meter = struct {
    backing: std.mem.Allocator,
    allocation_count: u64 = 0,
    allocated_bytes: u64 = 0,

    pub fn allocator(self: *Meter) std.mem.Allocator {
        return .{ .ptr = self, .vtable = &.{ .alloc = allocate, .resize = std.mem.Allocator.noResize, .remap = std.mem.Allocator.noRemap, .free = free } };
    }

    fn allocate(context: *anyopaque, bytes: usize, alignment: std.mem.Alignment, return_address: usize) ?[*]u8 {
        const self: *Meter = @ptrCast(@alignCast(context));
        const memory = self.backing.rawAlloc(bytes, alignment, return_address) orelse return null;
        self.allocation_count += 1;
        self.allocated_bytes += bytes;
        return memory;
    }

    fn free(context: *anyopaque, memory: []u8, alignment: std.mem.Alignment, return_address: usize) void {
        const self: *Meter = @ptrCast(@alignCast(context));
        self.backing.rawFree(memory, alignment, return_address);
    }
};
