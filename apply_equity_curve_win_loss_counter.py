import csv
from typing import List, Dict, Tuple

def calculate_5_sma(demo_values: List[float]) -> float:
    """Calculate 5-period simple moving average."""
    if len(demo_values) == 0:
        return 0.0
    return sum(demo_values[-5:]) / 5

def calculate_consecutive_losses_today(rows: List[Dict], current_index: int = None, target_date: str = None) -> int:
    """Calculate consecutive loss trades for the current day up to current_index.
    
    Args:
        rows: List of trade rows
        current_index: Index of the row to evaluate (for equity curve). If None, uses all rows.
        target_date: Date to check (for live trading). If None, uses rows[current_index].get('date')
    """
    if not rows:
        return 0
    
    # For live trading: use target_date (today's date) and check all rows
    if current_index is None:
        if target_date is None:
            return 0
        consecutive_losses = 0
        # Iterate backwards from the most recent trade
        for j in range(len(rows) - 1, -1, -1):
            row = rows[j]
            row_date = row.get('date', '')
            row_result = row.get('result', '').strip()
            
            # Stop if we reach a different day
            if row_date != target_date:
                break
            
            # Count consecutive SLs, stop on TP or CLOSE
            if row_result == 'SL':
                consecutive_losses += 1
            elif row_result in ('TP', 'CLOSE'):
                break
        
        return consecutive_losses
    
    # For equity curve: use current_index and get date from that row
    if current_index >= len(rows):
        return 0
    trade_date = target_date if target_date else rows[current_index].get('date', '')
    consecutive_losses = 0
    
    # Iterate backwards from the current trade to count consecutive SLs
    for j in range(current_index - 1, -1, -1):
        prev_row = rows[j]
        prev_date = prev_row.get('date', '')
        prev_result = prev_row.get('result', '').strip()
        
        # Stop if we reach a different day
        if prev_date != trade_date:
            break
        
        # Count consecutive SLs, stop on TP or CLOSE
        if prev_result == 'SL':
            consecutive_losses += 1
        elif prev_result in ('TP', 'CLOSE'):
            break
    
    return consecutive_losses

def determine_trade_decision(rows: List[Dict], current_index: int = None, target_date: str = None) -> Tuple[int, int, str]:
    """
    Determine trade decision based on new rules.
    
    Args:
        rows: List of trade rows
        current_index: Index of the row to evaluate (for equity curve). If None, uses all rows for live trading.
        target_date: Date to check (for live trading). If None, uses rows[current_index].get('date')
    
    Returns:
        Tuple of (is_trade, quantity_multiplier, reason)
        - is_trade: 1 for follow trade, -1 for reverse trade, 0 for no trade
        - quantity_multiplier: 1 or 2 based on consecutive losses
        - reason: "CONSECUTIVE-LOSSES", "LAST-LOSS", or ""
    """
    consecutive_losses_today = calculate_consecutive_losses_today(rows, current_index, target_date)
    
    # Check if last trade was SL (all-time rule)
    last_trade_result = ''
    if current_index is not None and current_index > 0:
        last_trade_result = rows[current_index - 1].get('result', '').strip()
    elif rows:
        # For live trading (current_index is None), check the most recent trade
        for row in reversed(rows):
            result = row.get('result', '').strip()
            if result:
                last_trade_result = result
                break
    
    # Determine if we should place live orders
    should_place_live_orders_consecutive = consecutive_losses_today >= 2
    should_place_live_orders_last_loss = last_trade_result == 'SL'
    
    # Determine is_trade state (1=follow, -1=reverse, 0=no trade)
    if should_place_live_orders_consecutive:
        # Consecutive loss rule: follow trade (normal direction)
        is_trade = 1
        reason = "CONSECUTIVE-LOSSES"
    elif should_place_live_orders_last_loss:
        # Last loss rule: reverse trade
        is_trade = -1
        reason = "LAST-LOSS"
    else:
        # No condition met: no trade
        is_trade = 0
        reason = ""
    
    # Determine quantity multiplier
    quantity_multiplier = 2 if consecutive_losses_today >= 3 else 1
    
    return is_trade, quantity_multiplier, reason

def apply_equity_curve_logic(input_file: str, output_file: str) -> None:
    """Read backup CSV, apply equity curve trading logic, and save to output."""
    
    # Read the backup CSV
    with open(input_file, 'r', newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    
    
    # Calculate derived fields
    win_loss_count = 0.0  # This is the Signal (win/loss counter)
    cumulative_profit_loss = 0.0  # This is the Demo Value (cumulative profit/loss)
    signals = []
    
    # First pass: calculate demo_value (cumulative profit_loss), signal (win/loss counter), and 5_sma
    for i, row in enumerate(rows):
        # Demo Value = cumulative profit/loss
        profit_loss_str = row.get('profit_loss', '0')
        profit_loss = float(profit_loss_str) if profit_loss_str and str(profit_loss_str).strip() else 0.0
        cumulative_profit_loss += profit_loss
        row['demo_value'] = round(cumulative_profit_loss, 2)
        
        # Signal = win/loss counter (+1 for TP, -1 for SL)
        result = row.get('result', '')
        if isinstance(result, str):
            result = result.strip()
        if result:
            if result == 'TP':
                win_loss_count += 1
            elif result == 'SL':
                win_loss_count -= 1
        row['signal'] = round(win_loss_count, 2)
        signals.append(win_loss_count)
        
        # 5 SMA = 5-period simple moving average of Signal
        if i >= 4:  # Need at least 5 data points (0-indexed)
            sma_5 = calculate_5_sma(signals)
            row['5_sma'] = round(sma_5, 2)
        else:
            row['5_sma'] = ''
    
    # Second pass: calculate is_trade, equity_curve_trading_value, and drawdown
    equity_curve_value = 0.0
    peak_value = 0.0
    
    for i, row in enumerate(rows):
        # Determine trade decision using shared logic
        is_trade, quantity_multiplier, _ = determine_trade_decision(rows, i)
        row['is_trade'] = is_trade
        
        # Calculate equity_curve_trading_value
        profit_loss_str = row.get('profit_loss', '0')
        profit_loss = float(profit_loss_str) if profit_loss_str and str(profit_loss_str).strip() else 0.0
        
        commission_str = row.get('commission', '0')
        commission = float(commission_str) if commission_str and str(commission_str).strip() else 0.0
        
        # Only calculate equity curve if orders are placed (is_trade != 0)
        if is_trade == 1:
            # Follow trade: add profit_loss
            equity_curve_trading_value = equity_curve_value + (profit_loss * quantity_multiplier)
        elif is_trade == -1:
            # Reverse trade: subtract profit_loss and 2*commission
            equity_curve_trading_value = equity_curve_value - (profit_loss * quantity_multiplier) - (2 * commission * quantity_multiplier)
        else:
            # No trade: no change
            equity_curve_trading_value = equity_curve_value
        
        equity_curve_value = equity_curve_trading_value
        row['equity_curve_trading_value'] = round(equity_curve_trading_value, 2)
        
        # Calculate drawdown
        peak_value = max(peak_value, equity_curve_value)
        drawdown = equity_curve_value - peak_value
        row['drawdown'] = round(drawdown, 2)
    
    # Define output fieldnames (preserve original order + new fields)
    fieldnames = [
        'date', 'create_time', 'trade_number', 'ticker', 'open_price',
        'take_profit', 'stoploss', 'quantity', 'result', 'side', 'multiplier',
        'bet', 'commission', 'profit_loss', 'demo_value', 'remark',
        '5_sma', 'signal', 'is_trade', 'equity_curve_trading_value', 'drawdown'
    ]
    
    # Write to output file
    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    

if __name__ == '__main__':
    input_csv = 'trade_record/trades_backup.csv'
    output_csv = 'trade_record/trades_2026.csv'
    apply_equity_curve_logic(input_csv, output_csv)
