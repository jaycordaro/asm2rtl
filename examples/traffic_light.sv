// Traffic light with a side-road sensor. Try: python rtl2asm.py examples/traffic_light.sv
module traffic_light #(
    parameter int GREEN_TIME  = 20,
    parameter int YELLOW_TIME = 4
) (
    input  logic clk,
    input  logic rst_n,
    input  logic car_waiting,           // a car is on the side road
    output logic main_green, main_yellow, main_red,
    output logic side_green, side_yellow, side_red
);
    typedef enum logic [1:0] {MAIN_GO, MAIN_SLOW, SIDE_GO, SIDE_SLOW} state_t;
    state_t state;
    logic [7:0] timer;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state <= MAIN_GO;
            timer <= '0;
        end else begin
            timer <= timer + 1'b1;
            case (state)
                MAIN_GO:
                    if (timer >= GREEN_TIME - 1) begin
                        timer <= timer;             // stay green until a car arrives
                        if (car_waiting) begin
                            state <= MAIN_SLOW;
                            timer <= '0;
                        end
                    end
                MAIN_SLOW: if (timer == YELLOW_TIME - 1) begin state <= SIDE_GO;   timer <= '0; end
                SIDE_GO:   if (timer == GREEN_TIME - 1)  begin state <= SIDE_SLOW; timer <= '0; end
                SIDE_SLOW: if (timer == YELLOW_TIME - 1) begin state <= MAIN_GO;   timer <= '0; end
            endcase
        end
    end

    always_comb begin
        {main_green, main_yellow, main_red} = 3'b001;
        {side_green, side_yellow, side_red} = 3'b001;
        case (state)
            MAIN_GO:   {main_green, main_yellow, main_red} = 3'b100;
            MAIN_SLOW: {main_green, main_yellow, main_red} = 3'b010;
            SIDE_GO:   {side_green, side_yellow, side_red} = 3'b100;
            SIDE_SLOW: {side_green, side_yellow, side_red} = 3'b010;
        endcase
    end
endmodule
