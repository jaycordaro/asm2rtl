// Memory, loops, an instance, a function and an internally synchronized reset
module add4 (input logic [3:0] a, b, output logic [3:0] y); assign y = a + b; endmodule
module mixed (input logic clk, rst_in, push, input logic [3:0] d, output logic [3:0] sum,
              output logic full, output logic [1:0] idx);
  typedef enum logic [1:0] {S_IDLE, S_FILL, S_SUM} st_t;
  st_t state;
  logic [1:0] sync;
  logic rst;
  always_ff @(posedge clk) sync <= {sync[0], rst_in};
  assign rst = sync[1] | rst_in;
  logic [3:0] mem [4];
  logic [3:0] acc, y;
  function automatic logic [1:0] inc(input logic [1:0] v); return v + 2'd1; endfunction
  add4 u_add (.a(acc), .b(mem[idx]), .y);
  always_ff @(posedge clk) begin
    if (rst) begin
      state <= S_IDLE; idx <= '0; sum <= '0; acc <= '0;
      for (int i = 0; i < 4; i++) mem[i] <= '0;
    end else begin
      unique case (state)
        S_IDLE: if (push) begin mem[0] <= d; idx <= inc(2'd0); state <= S_FILL; end
        S_FILL: if (push) begin
          mem[idx] <= d; idx <= inc(idx);
          if (&idx) begin state <= S_SUM; acc <= '0; end
        end
        S_SUM: begin
          acc <= y; idx <= inc(idx);
          if (idx == 2'd3) begin
            sum <= y; state <= S_IDLE;
            for (int i = 0; i < 4; i++) mem[i] <= mem[i] ^ 4'(i);
          end
        end
        default: state <= S_IDLE;
      endcase
    end
  end
  assign full = state == S_SUM;
endmodule
