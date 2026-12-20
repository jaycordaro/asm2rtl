# asm2rtl and rtl2asm

**asm2rtl** is an editor for algorithmic state machine (ASM) charts that writes SystemVerilog as you
draw. **rtl2asm** goes the other way: it turns a Verilog or SystemVerilog state machine into a chart.  This software was mostly vibe coded with Claude.  

![A GCD machine drawn in asm2rtl](docs/gcd.png)

## Install

Needs Python 3.12 or later (tested with 3.14 on macOS).

    git clone https://github.com/jaycordaro/asm2rtl.git
    cd asm2rtl
    python3 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt

## Run

    python asm2rtl.py                                 # open the editor
    python asm2rtl.py examples/gcd.asm.json           # open a chart
    python asm2rtl.py examples/traffic_light.sv       # open RTL as a chart
    python rtl2asm.py design.sv                       # RTL to <module>.asm.json
    python sv_gen.py chart.asm.json > chart.sv        # chart to RTL without the editor

## Examples

| File | What it is |
|---|---|
| `examples/gcd.asm.json` | chart: greatest common divisor by subtraction |
| `examples/uart_tx.asm.json` | chart: UART transmitter |
| `examples/traffic_light.sv` | RTL: traffic light with a side-road sensor |
| `examples/spi_regs.sv` | RTL: four registers behind [spi_slave_simple](https://github.com/jaycordaro/spi_slave_simple) |

`spi_regs.sv` shows an instance being carried along: the SPI slave stays in Other logic while the
controller becomes a chart. You need `spi_slave.sv` from that repository to simulate it.

## Drawing

- S, D or C, then click: place a state, decision or conditional output.
- Drag from the dot on a block to another block: draw an arrow. Drop on empty space to create a block there.
- Double-click or Return: edit the selected block. Delete removes the selection.
- Zoom: pinch, Cmd+scroll, Cmd+plus and Cmd+minus, or the buttons at the right of the toolbar. Cmd+0 fits the chart, and it stays fitted when the window is resized until you zoom or pan. Cmd+1 is actual size.
- Pan: two-finger scroll, hold space and drag, drag with the middle button, or the Pan tool (H).
- View > Page View (Cmd+Shift+P) splits a large chart into pages. An arrow that leaves a page ends in a
  tag such as `<E_IDLE  p1`, and a tag with the same name and the page it came from marks where it arrives.
  Click a tag to follow it; the arrows at the edges, Page Up and Page Down turn pages. You can edit text and draw arrows here,
  but add and move blocks with Page View off. Pages take the shape of the window, so page numbers can
  change when it is resized. File > Export Picture can save every page as a PDF, on letter paper.
- Edit > Arrange Chart lays the chart out again.

## Actions, one per line

| Text | Meaning |
|---|---|
| `busy` | 1 in this cycle, otherwise its default |
| `sel = 2'd3` | combinational value in this cycle |
| `cnt <= cnt + 1` | register, updates at the next clock edge |
| `for (int i = 0; i < N; i++) a[i] <= b[i]` | many transfers at the same clock edge |

A `for` loop is one action, not steps in time: everything in it happens in the same cycle. It can
hold `if`/`else`, nested loops and `begin ... end` over several lines. To repeat over clock cycles,
draw an arrow back to a state.

For an array, give its size in the Signals tab's Array column, such as `[16]` or `[N]`. Use `none`
as the reset value of a memory so tools can infer block RAM.

A signal uses either `=` or `<=` throughout the chart. If one path sets a signal twice, the later box wins.

In the Signals tab, **Reset / default** is the reset value of a register or the idle value of a
combinational signal. Blank means 0. `none` gives a register without reset, and `hold` one that
keeps its value while reset is active.

**Other logic** is SystemVerilog copied into the module beside the state machine: instances,
counters, functions. Tick a signal's Other logic box if that code drives it.

## rtl2asm

In the editor: File > Import Verilog. On the command line:

    rtl2asm.py pkg.sv design.sv --module ctrl --state cs -o ctrl.asm.json

Include any packages the module uses. `--state` names the state register if the wrong one is picked.

It handles one, two and three process styles, enum, localparam, literal and one-hot states, and
sync or async resets. Whatever does not depend on the state, or cannot be drawn (latches, instances,
functions, loops over anything but assignments), goes to Other logic unchanged.

It stops with a message when:

- the state register has no reset, or uses the falling clock edge
- the next state comes from another register, such as a saved return state
- a port is an inout, enum, struct or interface

Differences from the original module:

- Ports are reordered: clock, reset, inputs, outputs. Connect instances by name.
- A state code the original never names goes to the reset state.
- Power-up values of signals the chart drives are dropped; the reset sets them.
- Comments inside the state machine are not kept.

## Limits

One state machine per chart; a second one in the same module stays in Other logic or as a register.

## Tests

    pip install -r requirements-dev.txt
    python -m pytest tests

Most tests convert a design to a chart and back, then simulate both versions side by side. Those
need Icarus Verilog and Verilator, and are skipped without them.

## License

BSD 2-Clause, see [LICENSE](LICENSE). PyQt6, which the editor uses, has its own license (GPL or commercial).
