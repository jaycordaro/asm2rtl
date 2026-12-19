// Four registers behind an SPI slave. The slave comes from
// https://github.com/jaycordaro/spi_slave_simple and is needed to simulate, not to convert.
module spi_regs (
    input  logic       clk,             // more than 4x SCLK
    input  logic       reset_n,
    input  logic       SCLK, SSB, MOSI,
    output logic       MISO,
    output logic [7:0] led,             // register 0
    output logic       wrote            // one-cycle pulse after a write
);
    logic [6:0] reg_addr;
    logic       addr_dv, rxdv, rw;
    logic [7:0] rx_d, tx_d;

    spi_slave u_spi (
        .clk, .reset_n, .SCLK, .SSB, .MOSI, .MISO,
        .tx_d, .reg_addr, .addr_dv, .rx_d, .rxdv, .rw_out(rw)
    );

    logic [7:0] regs [4];
    assign tx_d = regs[reg_addr[1:0]];
    assign led  = regs[0];

    typedef enum logic [1:0] {IDLE, WAIT_DATA, STORE, WAIT_END} state_t;
    state_t state;

    always_ff @(posedge clk or negedge reset_n) begin
        if (!reset_n) begin
            state <= IDLE;
            wrote <= 1'b0;
            for (int i = 0; i < 4; i++) regs[i] <= '0;
        end else begin
            wrote <= 1'b0;
            case (state)
                IDLE: if (addr_dv) begin
                    if (rw) state <= WAIT_END;                      // the slave sends tx_d itself
                    else state <= WAIT_DATA;
                end
                WAIT_DATA: if (rxdv) state <= STORE;
                           else if (!addr_dv) state <= IDLE;        // master gave up
                STORE: begin
                    if (reg_addr < 4) begin
                        regs[reg_addr[1:0]] <= rx_d;
                        wrote <= 1'b1;
                    end
                    state <= WAIT_END;
                end
                WAIT_END:  if (!addr_dv) state <= IDLE;
            endcase
        end
    end
endmodule
