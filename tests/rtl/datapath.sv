// Controller with a separate datapath, next-value pairs, status wires and a debug port
module datapath #(parameter W = 8) (
    input  wire          clk, rst_n, en, start, abort,
    input  wire  [W-1:0] din,
    output wire  [W+1:0] total,
    output logic         valid, ld,
    output logic [4:0]   dbg,
    output logic [2:0]   cnt);
  typedef logic [W+1:0] sum_t;
  enum logic [2:0] {S_IDLE = 3'b001, S_ACC = 3'b010, S_OUT = 3'b100} st, st_nxt;
  logic [2:0] cnt_next;
  sum_t sum, sum_next;
  wire last = (cnt == 3'd5);      // status
  wire active = st != S_IDLE;
  logic [3:0] beat;
  // free-running beat counter
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) beat <= '0;
    else if (active) beat <= beat + 4'd1;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin st <= S_IDLE; cnt <= '0; sum <= '0; end
    else begin st <= st_nxt; cnt <= cnt_next; sum <= sum_next; end
  end
  always_comb begin
    st_nxt = st; cnt_next = cnt; sum_next = sum; ld = 1'b0;
    unique case (st)
      S_IDLE: if (start) begin st_nxt = S_ACC; cnt_next = '0; sum_next = '0; end
      S_ACC: begin
        if (en) begin
          ld = 1'b1;
          sum_next = sum + din;
          cnt_next = cnt + 3'd1;
          if (last) st_nxt = S_OUT;
        end
        if (abort) st_nxt = S_IDLE;
      end
      S_OUT: st_nxt = S_IDLE;
    endcase
  end
  assign valid = (st == S_OUT) ? ~abort : 1'b0;
  assign total = sum;
  assign dbg = {beat[1:0], st};
endmodule
