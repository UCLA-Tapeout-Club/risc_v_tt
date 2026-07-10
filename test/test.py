# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

import random

# ISA/ALU op encoding (see alu_ops.svh)
ADD, SUB, RIGHT_SHIFT, LEFT_SHIFT, AND, OR, XOR, WRITE = range(8)
ALU_OP_NAMES = {
    ADD: "ADD", SUB: "SUB", RIGHT_SHIFT: "RSHIFT", LEFT_SHIFT: "LSHIFT",
    AND: "AND", OR: "OR", XOR: "XOR", WRITE: "WRITE",
}
 
NOP = 0x00  # opcode=0(R-type), rd=0, rs2=0, alu_op=ADD -> reg0 unaffected, no dmem write
 
def make_insn(opcode, rd, rs2_field, alu_op):
    # ins[7]=opcode, ins[6:5]=rd, ins[4:3]=rs2/imm, ins[2:0]=alu_op
    return ((opcode & 1) << 7) | ((rd & 3) << 5) | ((rs2_field & 3) << 3) | (alu_op & 7)
 
def alu_compute(op, a, b):
    b5 = b & 0x1F
    if op == ADD:
        return (a + b) & 0xFF
    if op == SUB:
        return (a - b) & 0xFF
    if op == RIGHT_SHIFT:
        return (a >> b5) & 0xFF
    if op == LEFT_SHIFT:
        return (a << b5) & 0xFF
    if op == AND:
        return a & b
    if op == OR:
        return a | b
    if op == XOR:
        return a ^ b
    return a & 0xFF  # WRITE (and any unused default) -> passthrough of a
 
class GoldenCPU:
    # Reference model. Registers reset to 0,1,2,3; DMEM resets to 0. Executes 4 instructions (PC = 0,1,2,3), matching run_controller's behavior of halting once the 2-bit PC wraps back to 0.
 
    def __init__(self):
        self.regs = [0, 1, 2, 3]
        self.dmem = 0
 
    def run(self, program):
        assert len(program) == 4
        for insn in program:
            opcode = (insn >> 7) & 1
            rd = (insn >> 5) & 3
            rs2f = (insn >> 3) & 3
            op = insn & 7
            a = self.regs[rd]
            b = rs2f if opcode == 1 else self.regs[rs2f]
            result = alu_compute(op, a, b)
            if op == WRITE:
                self.dmem = result
            if rd != 0:
                self.regs[rd] = result
        return self.dmem
 
# SPI driver
class SpiDriver:
    # Bit-bangs uio[0:3] = CS, MOSI, MISO, SCK in SPI mode 0 (CPOL=0, CPHA=0).
 
    CS, MOSI, MISO, SCK = 0, 1, 2, 3
 
    def __init__(self, dut, half_period_cycles=8):
        self.dut = dut
        self.half = half_period_cycles
        # Keep our own shadow of uio_in and only ever write from it.
        self._shadow = 1 << self.CS  # CS idle-high, sclk=0, mosi=0
        self.dut.uio_in.value = self._shadow
 
    def _set(self, bit, value):
        if value:
            self._shadow |= (1 << bit)
        else:
            self._shadow &= ~(1 << bit) & 0xFF
        self.dut.uio_in.value = self._shadow
 
    async def _delay(self):
        await ClockCycles(self.dut.clk, self.half)
 
    def _miso(self):
        return (int(self.dut.uio_out.value) >> self.MISO) & 1
 
    async def _clock_byte(self, byte_out):
        received = 0
        for i in range(7, -1, -1):
            bit = (byte_out >> i) & 1
            self._set(self.SCK, 0)
            self._set(self.MOSI, bit)
            await self._delay()
            # Sample MISO now, using the value the slave finished preparing during the previous bit's high phase (see module docstring).
            received = (received << 1) | self._miso()
            self._set(self.SCK, 1)
            await self._delay()
        return received
 
    async def transfer(self, cmd_byte, data_byte):
        # One full 2-byte SPI packet. Returns the byte shifted out on MISO during the data phase (only meaningful for the two debug-read cmds).
        self._set(self.SCK, 0)
        self._set(self.CS, 0)
        await self._delay()  # let cs_n_sync register CS asserted
        await self._clock_byte(cmd_byte)
        data_miso = await self._clock_byte(data_byte)
        self._set(self.SCK, 0)
        self._set(self.CS, 1)
        await self._delay()
        return data_miso
 
    # Convenience wrappers for the documented command set
    async def write_imem(self, slot, insn_byte):
        assert 0 <= slot <= 3
        await self.transfer(0x80 | slot, insn_byte)
 
    async def write_control(self, cpu_start=0, cpu_step=0):
        await self.transfer(0x84, (1 if cpu_start else 0) | ((1 if cpu_step else 0) << 1))
 
    async def read_dmem(self):
        return await self.transfer(0x05, 0x00)
 
    async def read_pc(self):
        return await self.transfer(0x06, 0x00) & 0x3
 
# Helpers
def pin_dmem(dut):
    return int(dut.uo_out.value) & 0xFF
 
 
def pin_pc(dut):
    return (int(dut.uio_out.value) >> 4) & 0x3
 
 
def pin_cpu_done(dut):
    return (int(dut.uio_out.value) >> 6) & 0x1
 
 
async def reset_dut(dut):
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = (1 << SpiDriver.CS)  # cs_n idle high
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
 
 
async def wait_cpu_done(dut, timeout_cycles=500):
    for _ in range(timeout_cycles):
        if pin_cpu_done(dut):
            return
        await RisingEdge(dut.clk)
    assert False, "Timed out waiting for cpu_done"
 
 
async def load_and_run(dut, spi, program):
    # Write a 4-instruction program over SPI, start the CPU, wait for done.
    for slot, insn in enumerate(program):
        await spi.write_imem(slot, insn)
    await spi.write_control(cpu_start=1)
    await wait_cpu_done(dut)
 
 
def start_clock(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
 
 
# Tests
@cocotb.test()
async def test_reset_defaults(dut):
    # After reset, DMEM should read 0 and PC should read 0, both via pins and via the SPI debug-read commands, with no program loaded/started.
    start_clock(dut)
    spi = SpiDriver(dut)
    await reset_dut(dut)
 
    assert pin_dmem(dut) == 0, f"dmem pin={pin_dmem(dut)} expected 0 after reset"
    assert pin_pc(dut) == 0, f"pc pin={pin_pc(dut)} expected 0 after reset"
    assert pin_cpu_done(dut) == 0
 
    dmem_over_spi = await spi.read_dmem()
    assert dmem_over_spi == 0, f"SPI dmem read={dmem_over_spi} expected 0"
    pc_over_spi = await spi.read_pc()
    assert pc_over_spi == 0, f"SPI pc read={pc_over_spi} expected 0"
 
 
@cocotb.test()
async def test_register_reset_values(dut):
    # r0..r3 should reset to 0,1,2,3. Verify via WRITE-only programs (WRITE ri to dmem, for each i), matching the golden model.
    start_clock(dut)
    spi = SpiDriver(dut)
 
    for reg in range(4):
        await reset_dut(dut)
        golden = GoldenCPU()
        program = [
            make_insn(0, reg, 0, WRITE),  # WRITE r{reg} -> dmem
            NOP, NOP, NOP,
        ]
        expected = golden.run(program)
        await load_and_run(dut, spi, program)
 
        got_pin = pin_dmem(dut)
        got_spi = await spi.read_dmem()
        assert got_pin == expected, f"reg{reg}: pin dmem={got_pin} expected {expected}"
        assert got_spi == expected, f"reg{reg}: SPI dmem={got_spi} expected {expected}"
 
 
@cocotb.test()
async def test_cpu_done_and_pc_wrap(dut):
    # cpu_done should assert only after all 4 instructions run, and PC should read back 0 afterwards (2-bit PC wraps 3 -> 0 on the halting edge).
    start_clock(dut)
    spi = SpiDriver(dut)
    await reset_dut(dut)
 
    program = [make_insn(0, 1, 2, ADD), make_insn(0, 1, 0, WRITE), NOP, NOP]
    for slot, insn in enumerate(program):
        await spi.write_imem(slot, insn)
 
    assert pin_cpu_done(dut) == 0
    await spi.write_control(cpu_start=1)
    await wait_cpu_done(dut)
 
    assert pin_cpu_done(dut) == 1
    assert pin_pc(dut) == 0, "PC should have wrapped to 0 once halted"
    pc_over_spi = await spi.read_pc()
    assert pc_over_spi == 0
 
 
@cocotb.test()
async def test_alu_ops_r_type(dut):
    # Exercise every ALU op in R-type (register-register) form.
    start_clock(dut)
    spi = SpiDriver(dut)
 
    for op in range(8):
        for rd, rs2 in [(1, 2), (2, 3), (3, 1)]:
            await reset_dut(dut)
            golden = GoldenCPU()
            program = [
                make_insn(0, rd, rs2, op),      # r{rd} = r{rd} OP r{rs2}
                make_insn(0, rd, 0, WRITE),      # WRITE r{rd} -> dmem
                NOP, NOP,
            ]
            expected = golden.run(program)
            await load_and_run(dut, spi, program)
            got = pin_dmem(dut)
            assert got == expected, (
                f"R-type {ALU_OP_NAMES[op]} rd={rd} rs2={rs2}: "
                f"dmem={got} expected {expected}"
            )
 
 
@cocotb.test()
async def test_alu_ops_i_type(dut):
    # Exercise every ALU op in I-type (register-immediate) form. The immediate is the raw 2-bit rs2 field (0-3).
    start_clock(dut)
    spi = SpiDriver(dut)
 
    for op in range(8):
        for rd, imm in [(1, 3), (2, 1), (3, 2)]:
            await reset_dut(dut)
            golden = GoldenCPU()
            program = [
                make_insn(1, rd, imm, op),       # r{rd} = r{rd} OP imm
                make_insn(0, rd, 0, WRITE),      # WRITE r{rd} -> dmem
                NOP, NOP,
            ]
            expected = golden.run(program)
            await load_and_run(dut, spi, program)
            got = pin_dmem(dut)
            assert got == expected, (
                f"I-type {ALU_OP_NAMES[op]} rd={rd} imm={imm}: "
                f"dmem={got} expected {expected}"
            )
 
 
@cocotb.test()
async def test_two_instruction_sequence_random(dut):
    # Randomized two-op-then-write sequences, cross-checked against themgolden model, to catch any register-forwarding/ timing bugs that a single-instruction test wouldn't exercise.
    start_clock(dut)
    spi = SpiDriver(dut)
    random.seed(42)
 
    for _ in range(15):
        rd = random.randint(1, 3)
        op1 = random.randint(0, 6)  # avoid WRITE for the first (setup) op
        opcode1 = random.randint(0, 1)
        rs2_1 = random.randint(0, 3)
        op2 = random.randint(0, 6)
        opcode2 = random.randint(0, 1)
        rs2_2 = random.randint(0, 3)
 
        program = [
            make_insn(opcode1, rd, rs2_1, op1),
            make_insn(opcode2, rd, rs2_2, op2),
            make_insn(0, rd, 0, WRITE),
            NOP,
        ]
        await reset_dut(dut)
        golden = GoldenCPU()
        expected = golden.run(program)
        await load_and_run(dut, spi, program)
        got = pin_dmem(dut)
        assert got == expected, (
            f"program={[hex(i) for i in program]}: dmem={got} expected {expected}"
        )
 
 
@cocotb.test()
async def test_cpu_step(dut):
    # cpu_step should advance the PC by one cycle per pulse, without requiring cpu_start.
    start_clock(dut)
    spi = SpiDriver(dut)
    await reset_dut(dut)
 
    assert pin_pc(dut) == 0
    for expected_pc in [1, 2, 3, 0]:
        await spi.write_control(cpu_step=1)
        got = pin_pc(dut)
        assert got == expected_pc, f"after step: pc={got} expected {expected_pc}"