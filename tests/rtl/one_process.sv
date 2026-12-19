// Single clocked process, synchronous reset, defaults before the reset test
module one_process #(parameter int W = 8, localparam int CW = $clog2(W)) (
    input  logic          clk, rst, valid,
    input  logic [W-1:0]  data,
    output logic          ready, sout, strobe,
    output logic [CW:0]   left);
  localparam [1:0] IDLE = 2'd0, LOAD = 2'd1, SHIFT = 2'd2, GAP = 2'd3;
  logic [1:0] st;
  logic [W-1:0] sh;
  always_ff @(posedge clk) begin
    strobe <= 1'b0;
    if (rst) begin
      st <= IDLE; ready <= 1'b0; left <= '0; sout <= 1'b1;
    end else begin
      ready <= 1'b0;
      case (st)
        IDLE: begin
          ready <= 1'b1;
          if (valid && ready) begin ready <= 1'b0; sh <= data; st <= LOAD; end
        end
        LOAD: begin left <= W; st <= SHIFT; end
        SHIFT: begin
          {sout, sh} <= {sh, 1'b0};
          left <= left - 1'b1;
          if (left == 1) begin strobe <= 1'b1; st <= st + 2'd1; end
        end
        GAP: if (!valid) begin sout <= 1'b1; st <= IDLE; end
      endcase
    end
  end
endmodule
