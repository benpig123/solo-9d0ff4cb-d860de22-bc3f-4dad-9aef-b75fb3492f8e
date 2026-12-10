//==============================================================================
// bridge_scan.v
//
// 试印片桥连（导电墨迹接通两极）检测模块。
//
// 工作方式
// --------
// 本模块不自己产生读行时序：它观察读行模块（read_line.v）的 shift_clk /
// line_done，在 shift_clk 的每一个实际上升沿，按从左到右的顺序采样上一拍
// 送来的 ink_bit，形成本行的 8 列墨点（列 0 = 最左列，列 7 = 最右列）。
//
//   - 首列（col 0）贴着左电极，末列（col 7）贴着右电极。任一列的墨点
//     与同极相连即视为该列接到该极。
//   - 同一行相邻列、相邻行同一列共享一条边时，两个墨点连通。
//   - 连通分量可以沿先前收下的行绕回，因此不能只看当前行，也不能只向下
//     传播；模块保存“最后一行 8 个格子的连通关系 + 各分量是否触到左/右
//     极”的边界摘要，新收一行时在 8+8 个节点上合并即可。任何时刻只要某
//     分量同时触到左、右极，就判为桥连。
//
// 行标记与重扫
// ------------
//   - line_done 拍同时采样 row_accept / row_rescan：
//       * row_rescan=1：本行 8 列作废，不占行号，不更新连通摘要；
//       * 否则（row_accept=1 或两者都 0 的默认收行）：收下本行，行号从 1
//         开始递增，并检测桥连。//   - can_read 在复位后为 1，读行请求（read_req）到来后为 0；一行处理完
//     的 line_done 拍重新置 1。机台看到 can_read=1 才送下一行；该拍
//     first_bridge_row（bridge_row）已经包含本行判定，并保持到整片结束。
//   - 一片最多收下 MAX_ROWS(=64) 行；超出的收行请求置 overflow 并忽略。
//
// 可综合性
// --------
//   * 一个 posedge clk 时序块保存全部状态；
//   * 一个 always @* 组合块完整赋值 link/new_left/new_right/new_bridge，
//     所有分支均赋值，不推断锁存器；
//   * 无组合反馈到时序块以外、无异步复位、无初始化依赖。
//==============================================================================

`timescale 1ns / 1ps

module bridge_scan #(
  parameter integer COLS     = 8,   // 每行像素（列）数
  parameter integer MAX_ROWS = 64   // 每片最多收下的行数
) (
  input  wire              clk,
  input  wire              rst,         // 整片复位（同步高有效）
  input  wire              read_req,    // 读行请求：开始一行
  input  wire              shift_clk,   // 读行模块的移位时钟
  input  wire              line_done,   // 读行模块的行完成脉冲
  input  wire              ink_bit,     // 逐拍墨迹电平；在 shift_clk 上升沿采样
  input  wire              row_accept,  // line_done 拍：收下本行
  input  wire              row_rescan,  // line_done 拍：重扫，本行作废
  output reg               can_read,    // 可开读：可以送下一行
  output reg  [6:0]        bridge_row,  // 首次桥连行号（1..64；未接通为 0）
  output reg  [6:0]        rows_accepted, // 已收下的行数
  output reg  [COLS-1:0]   last_ink_mask, // 最近一次收下行的 8 列墨点
  output wire [3:0]        sample_count,  // 本行已采列数（0..8）
  output reg               overflow       // 超过 MAX_ROWS 仍在收行
);

  //--------------------------------------------------------------------------
  // 边界摘要
  //--------------------------------------------------------------------------
  reg [COLS-1:0] prev_mask;              // 上一收下行各列是否有墨
  reg [COLS-1:0] prev_link  [0:COLS-1];  // prev_link[i][j]: 上一行 i、j 连通
  reg [COLS-1:0] prev_left;              // 上一行该格所在分量触到左极
  reg [COLS-1:0] prev_right;             // 上一行该格所在分量触到右极

  //--------------------------------------------------------------------------
  // 本行采样
  //--------------------------------------------------------------------------
  reg [COLS-1:0] ink_row;
  reg [3:0]      sample_cnt;
  reg            shift_d;
  reg            busy;

  localparam [3:0] COLS_COUNT     = COLS;      // 8 -> 4'd8
  localparam [6:0] MAX_ROWS_LIMIT = MAX_ROWS;  // 64 -> 7'd64

  assign sample_count = sample_cnt;

  //--------------------------------------------------------------------------
  // 组合合并：把新收下行与上一行边界摘要合并，得到新的边界摘要。
  // 所有输出在块首无条件清零，随后按分支赋值，因此不会推断锁存器。
  //--------------------------------------------------------------------------
  reg [COLS-1:0] link      [0:COLS-1];
  reg [COLS-1:0] left_init;
  reg [COLS-1:0] right_init;
  reg [COLS-1:0] new_left;
  reg [COLS-1:0] new_right;
  reg            new_bridge;

  integer ci, cj, ck;

  always @* begin
    for (ci = 0; ci < COLS; ci = ci + 1) begin
      link[ci]       = {COLS{1'b0}};
      left_init[ci]  = 1'b0;
      right_init[ci] = 1'b0;
      new_left[ci]   = 1'b0;
      new_right[ci]  = 1'b0;
    end
    new_bridge = 1'b0;

    // 本行内部的水平共边，以及经上一行同一列向下的垂直共边。
    for (ci = 0; ci < COLS; ci = ci + 1) begin
      if (ink_row[ci]) begin
        link[ci][ci] = 1'b1;
        if (ci > 0 && ink_row[ci-1])
          link[ci][ci-1] = 1'b1;
        if (ci < COLS-1 && ink_row[ci+1])
          link[ci][ci+1] = 1'b1;

        // 垂直连到上一行同一列；上一行该列若属于某个已连通行分量，
        // 则本行该列也继承了该分量所连到的所有上一行边界格。
        if (prev_mask[ci]) begin
          left_init[ci]  = prev_left[ci];
          right_init[ci] = prev_right[ci];
          for (cj = 0; cj < COLS; cj = cj + 1) begin
            if (ink_row[cj] && prev_mask[cj] && prev_link[ci][cj])
              link[ci][cj] = 1'b1;
          end
        end

        // 首、末列各自贴着左、右电极。
        if (ci == 0)         left_init[ci]  = 1'b1;
        if (ci == COLS-1)    right_init[ci] = 1'b1;
      end
    end

    // 8 个节点的传递闭包（Floyd-Warshall，常量上界，可综合）。
    for (ck = 0; ck < COLS; ck = ck + 1)
      for (ci = 0; ci < COLS; ci = ci + 1)
        if (link[ci][ck])
          for (cj = 0; cj < COLS; cj = cj + 1)
            if (link[ck][cj])
              link[ci][cj] = 1'b1;

    // 汇总每个分量是否触到两极。
    for (ci = 0; ci < COLS; ci = ci + 1) begin
      if (ink_row[ci]) begin
        for (cj = 0; cj < COLS; cj = cj + 1) begin
          if (link[ci][cj]) begin
            new_left[ci]  = new_left[ci]  | left_init[cj];
            new_right[ci] = new_right[ci] | right_init[cj];
          end
        end
        if (new_left[ci] && new_right[ci])
          new_bridge = 1'b1;
      end
    end
  end

  //--------------------------------------------------------------------------
  // 时序：采样八列、收行/重扫、更新边界摘要与首次桥连行号。
  //--------------------------------------------------------------------------
  integer ri;

  always @(posedge clk) begin
    if (rst) begin
      can_read       <= 1'b1;
      bridge_row     <= 7'd0;
      rows_accepted  <= 7'd0;
      last_ink_mask  <= {COLS{1'b0}};
      overflow       <= 1'b0;
      prev_mask      <= {COLS{1'b0}};
      prev_left      <= {COLS{1'b0}};
      prev_right     <= {COLS{1'b0}};
      for (ri = 0; ri < COLS; ri = ri + 1)
        prev_link[ri] <= {COLS{1'b0}};
      ink_row        <= {COLS{1'b0}};
      sample_cnt     <= 4'd0;
      shift_d        <= 1'b0;
      busy           <= 1'b0;
    end else begin
      shift_d <= shift_clk;

      if (line_done && busy) begin
        // 一行结束：先处理收行/重扫，再允许下一行。
        if (row_rescan) begin
          // 重扫：原位的 8 列作废，不占行号，不参与桥连。
          can_read   <= 1'b1;
          busy       <= 1'b0;
          sample_cnt <= 4'd0;
          ink_row    <= {COLS{1'b0}};
        end else begin
          // 收行（row_accept，或未显式标记时的默认行为）。
          if (sample_cnt == COLS_COUNT && rows_accepted < MAX_ROWS_LIMIT) begin
            rows_accepted <= rows_accepted + 7'd1;
            last_ink_mask <= ink_row;
            prev_mask     <= ink_row;
            prev_left     <= new_left;
            prev_right    <= new_right;
            for (ri = 0; ri < COLS; ri = ri + 1)
              prev_link[ri] <= link[ri];
            if (new_bridge && bridge_row == 7'd0)
              bridge_row <= rows_accepted + 7'd1;
          end else if (rows_accepted >= MAX_ROWS_LIMIT) begin
            overflow <= 1'b1;
          end
          can_read   <= 1'b1;
          busy       <= 1'b0;
          sample_cnt <= 4'd0;
          ink_row    <= {COLS{1'b0}};
        end
      end else if (read_req) begin
        // 新的一行开始：清采样，等读行模块的移位上升沿。
        can_read   <= 1'b0;
        busy       <= 1'b1;
        sample_cnt <= 4'd0;
        ink_row    <= {COLS{1'b0}};
      end else if (shift_clk && !shift_d && busy) begin
        // 实际移位上升沿：从左到右采一列。
        if (sample_cnt < COLS_COUNT) begin
          ink_row[sample_cnt] <= ink_bit;
          sample_cnt <= sample_cnt + 4'd1;
        end
      end else if (line_done && !busy) begin
        // 未请求却收到行完成：保持可开读，不改变行摘要。
        can_read <= 1'b1;
      end
    end
  end

endmodule
