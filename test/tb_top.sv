`default_nettype none
`timescale 1ns/1ps

module tb_top;

    localparam integer CLK_HALF_PERIOD_NS = 10;   // 50 MHz system clock
    localparam integer SPI_HALF_PERIOD_NS = 200;  // 2.5 MHz SPI clock (reconfigurable in the future)
    localparam integer DONE_TIMEOUT_CYCLES = 100; // Timeout for waiting for CPU_DONE signal

    // SPI pins
    localparam integer PIN_CS       = 0;
    localparam integer PIN_MOSI     = 1;
    localparam integer PIN_MISO     = 2;
    localparam integer PIN_SCK      = 3;
    // PC pins
    localparam integer PIN_PC0      = 4;
    localparam integer PIN_PC1      = 5;
    // CPU_DONE pin for debugging
    localparam integer PIN_CPU_DONE = 6;

    logic clk;
    logic rst_n;
    logic ena;
    logic [7:0] ui_in;
    logic [7:0] uio_in;
    logic [7:0] uo_out;
    logic [7:0] uio_out;
    logic [7:0] uio_oe;

    wire miso = uio_out[PIN_MISO];
    wire cpu_done = uio_out[PIN_CPU_DONE];
    wire [1:0] debug_pc = {uio_out[PIN_PC1], uio_out[PIN_PC0]};

    tt_um_spi_reg_bank dut (
        .ui_in(ui_in),
        .uo_out(uo_out),
        .uio_in(uio_in),
        .uio_out(uio_out),
        .uio_oe(uio_oe),
        .ena(ena),
        .clk(clk),
        .rst_n(rst_n)
    );

    initial clk = 1'b0;
    always #(CLK_HALF_PERIOD_NS) clk = ~clk;

    initial begin
        $dumpfile("tb_top.vcd");
        $dumpvars(0, tb_top);
    end

    // The SPI slave uses mode 0
    // Send one byte over SPI and receive one byte back
    task automatic spi_byte(
        input  logic [7:0] tx_byte, //Input
        output logic [7:0] rx_byte  //Output
    );
        integer bit_index;
        begin
            rx_byte = 8'h00;
            for (bit_index = 7; bit_index >= 0; bit_index = bit_index - 1) begin
                uio_in[PIN_SCK] = 1'b0;
                uio_in[PIN_MOSI] = tx_byte[bit_index];
                #(SPI_HALF_PERIOD_NS); // Wait for the slave to sample MOSI on the rising edge of SCK
                uio_in[PIN_SCK] = 1'b1; 
                rx_byte = {rx_byte[6:0], miso};
                #(SPI_HALF_PERIOD_NS); // Wait to shuffle the next bit 
            end
            uio_in[PIN_SCK] = 1'b0;
        end
    endtask

    // Send command and data and receive data back
    task automatic spi_transaction(
        input  logic [7:0] command,
        input  logic [7:0] data_out,
        output logic [7:0] data_in
    );
        logic [7:0] ignored_command_response;
        begin
            uio_in[PIN_SCK] = 1'b0;
            uio_in[PIN_CS] = 1'b0;
            #(SPI_HALF_PERIOD_NS); // Wait for the slave to sample CS on the rising edge of SCK

            spi_byte(command, ignored_command_response); // no response expected for command byte
            spi_byte(data_out, data_in); // data_in is the response to the data_out byte

            //end the transaction
            uio_in[PIN_SCK] = 1'b0;
            uio_in[PIN_CS] = 1'b1;
            uio_in[PIN_MOSI] = 1'b0;
            #(SPI_HALF_PERIOD_NS);
        end
    endtask

    // Helper to just send the command and data
    task automatic spi_write(
        input logic [7:0] command,
        input logic [7:0] data
    );
        logic [7:0] ignored_response;
        begin
            spi_transaction(command, data, ignored_response);
        end
    endtask

    // Function to timeout if sumulation too long
    task automatic wait_for_cpu_done;
        integer cycle_count;
        begin : wait_loop
            for (cycle_count = 0; cycle_count < DONE_TIMEOUT_CYCLES; cycle_count = cycle_count + 1) begin
                @(posedge clk);
                if (cpu_done) begin
                    disable wait_loop;
                end
            end
            $fatal(1, "Timed out waiting for CPU_DONE");
        end
    endtask

    logic [7:0] spi_read_data;

    initial begin
        // Initial State
        ena = 1'b1;
        ui_in = 8'h00; //unused
        uio_in = 8'h00;
        uio_in[PIN_CS] = 1'b1;
        uio_in[PIN_SCK] = 1'b0;
        uio_in[PIN_MOSI] = 1'b0;
        
        rst_n = 1'b0;
        repeat (10) @(posedge clk);
        rst_n = 1'b1;
        repeat (5) @(posedge clk);

        // Check reset behavior
        if (uo_out !== 8'h00 || debug_pc !== 2'b00 || cpu_done !== 1'b0) begin
            $fatal(
                1,
                "Bad reset state: DMEM=%02h PC=%0d CPU_DONE=%b",
                uo_out,
                debug_pc,
                cpu_done
            );
        end

        // Program: (smoke test)
        //   0x30: ADD r1, r2  -> r1 = 1 + 2 = 3. 
        //   0x27: WRITE r1    -> DMEM = r1 = 3. copies r1 into DMEM
        //   0x00: NOP
        //   0x00: NOP
        spi_write(8'h80, 8'b00110000); // ADD r1, r2 -> 0 | 01 | 10 | 000
        spi_write(8'h81, 8'b00100111); // Write r1   -> 0 | 01 | 00 | 111
        spi_write(8'h82, 8'h00); // spi_write(8'b1000_0010, 8'b0000_0000);
        spi_write(8'h83, 8'h00); // spi_write(8'b1000_0011, 8'b0000_0000);

        // Control register bit 0 starts the CPU.
        spi_write(8'h84, 8'h01);
        wait_for_cpu_done();

        if (debug_pc !== 2'b00) begin
            $fatal(1, "PC did not wrap to zero: PC=%0d", debug_pc);
        end
        if (uo_out !== 8'h03) begin
            $fatal(1, "Wrong result on uo_out: got %02h, expected 03", uo_out);
        end

        // Command 0x05 reads the current DMEM value during the dummy byte.
        spi_transaction(8'h05, 8'h00, spi_read_data);
        if (spi_read_data !== 8'h03) begin
            $fatal(1, "Wrong SPI DMEM readback: got %02h, expected 03", spi_read_data);
        end

        // Program 2 depends on Program 1 leaving r1 = 3.
        // Register state here: r0=0, r1=3, r2=2, r3=3
        // 0x31: SUB    r1, r2 -> r1 = 3 - 2 = 1
        // 0xBB: LSHIFT r1, 3  -> r1 = 1 << 3 = 8
        // 0x36: XOR    r1, r2 -> r1 = 8 ^ 2 = 10 (0x0A)
        // 0x27: WRITE  r1     -> DMEM = 0x0A

        spi_write(8'h80, 8'h31);
        spi_write(8'h81, 8'hBB);
        spi_write(8'h82, 8'h36);
        spi_write(8'h83, 8'h27);

        // Start CPU
        spi_write(8'h84, 8'h01);
        wait_for_cpu_done();
        
        if (uo_out !== 8'h0A) begin
            $fatal(1, "Wrong result on uo_out: got %02h, expected 0A", uo_out);
        end
        spi_transaction(8'h05, 8'h00, spi_read_data);
        if (spi_read_data !== 8'h0A) begin
            $fatal(1,"Wrong SPI DMEM readback: got %02h, expected 0A",spi_read_data);
        end

        $display("PASS: SPI loaded and ran the program; pin and MISO result = %02h", spi_read_data);
        $finish;
    end
    
endmodule

/* verilator lint_on UNUSEDSIGNAL */
`default_nettype wire
