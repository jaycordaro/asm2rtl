// Nested case on an input, wildcards, inside, shared items
module opcodes (input logic clk, rst, input logic [3:0] op, input logic [1:0] irq, ready,
                output logic [1:0] sel, output logic we, halted, output logic [3:0] hist);
  typedef enum {FETCH, EXEC, MEM, HALT} state_t;
  state_t state, next;
  always_ff @(posedge clk) state <= rst ? FETCH : next;
  always_comb begin
    next = state; sel = 2'd0; we = 0; halted = 0;
    case (state)
      FETCH: if (|ready) next = EXEC;
      EXEC: begin
        casez (op)
          4'b00??: begin sel = op[1:0]; next = FETCH; end
          4'b010?, 4'b1000: begin sel = 2'd2; next = MEM; end
          4'b1111: next = HALT;
          default: if (op inside {4'd9, [4'd11:4'd13]}) sel = 2'd3; else next = FETCH;
        endcase
      end
      MEM: begin
        we = op[0];
        case (irq)
          0: if (ready == 2'd3) next = FETCH;
          1, 2: next = FETCH;
        endcase
      end
      HALT: begin halted = 1; if (irq == 2'b11) next = FETCH; end
    endcase
  end
  always_ff @(posedge clk)
    if (rst) hist <= 0;
    else if (state inside {EXEC, MEM}) hist <= {hist[2:0], we};
endmodule
