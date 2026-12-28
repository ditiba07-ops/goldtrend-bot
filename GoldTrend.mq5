// Gold trend robot for MetaTrader 5. The same rule as trend_backtest.py, see README.md for the results.
// Once a day: own gold while the last daily close is above the close 60 trading days earlier, otherwise own nothing.
// One position, never sells short, never adds to a loser. Attach to a gold chart (XAUUSD), any timeframe.
// On a real account it does nothing until RealMoney is set to YES. It can lose money.
#property version "1.00"
#include <Trade/Trade.mqh>

input string RealMoney = "";      // Type YES to allow trading on a REAL account
input double Size      = 0.5;     // Position / account value (0.5 = $5,000 of gold per $10,000)
input int    Days      = 60;      // Compare with the close this many trading days earlier
input double StopPct   = 10.0;    // Emergency stop, % below the buying price
input double MaxDrop   = 30.0;    // Close and stop for good after this % drop from the account's high
input long   Magic     = 990202;  // Marks this robot's position

CTrade   trade;
datetime lastTry = 0;
string   said = "";

void Say(string text)                       // each new message once, also in the corner of the chart
{
   if(text == said) return;
   said = text;
   Comment("GoldTrend: " + text);
   Print(text);
}

string Key(string name) { return "GoldTrend_" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + IntegerToString(Magic) + "_" + name; }

int OnInit()
{
   if(Size <= 0 || Size > 2 || Days < 5 || StopPct <= 0 || StopPct >= 50 || MaxDrop <= 0 || MaxDrop >= 100)
      return INIT_PARAMETERS_INCORRECT;
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_REAL && RealMoney != "YES")
   { Alert("GoldTrend: this is a REAL account. To allow it, set RealMoney to YES."); return INIT_FAILED; }
   trade.SetExpertMagicNumber(Magic);
   trade.SetTypeFillingBySymbol(_Symbol);
   return INIT_SUCCEEDED;
}

// 1 = up, 0 = not up, -1 = prices not ready. stopped: when the emergency stop was hit, 0 = never.
// After a stop it counts as up only if the trend has been down for at least one day since.
int Trend(datetime stopped)
{
   MqlRates all[];
   int n = CopyRates(_Symbol, PERIOD_D1, 1, Days * 2 + 400, all);      // closed days only, oldest first
   int kept = 0;
   for(int i = 0; i < n; i++)                                          // some brokers have a short Sunday candle
   {
      MqlDateTime d;
      TimeToStruct(all[i].time, d);
      if(d.day_of_week == 0 || d.day_of_week == 6) continue;
      all[kept] = all[i];
      kept++;
   }
   if(kept <= Days) return -1;
   if(all[kept - 1].close <= all[kept - 1 - Days].close) return 0;
   if(stopped == 0) return 1;
   for(int i = kept - 1; i >= Days && all[i].time + 86400 > stopped; i--)
      if(all[i].close <= all[i - Days].close) return 1;
   return all[Days].time > stopped ? 1 : 0;
}

// When the last position of this robot was closed by its stop, 0 if it was closed in another way.
datetime Stopped()
{
   if(!HistorySelect(0, TimeCurrent() + 86400)) return TimeCurrent();
   for(int i = HistoryDealsTotal() - 1; i >= 0; i--)
   {
      ulong deal = HistoryDealGetTicket(i);
      if(deal == 0 || HistoryDealGetString(deal, DEAL_SYMBOL) != _Symbol) continue;
      if(HistoryDealGetInteger(deal, DEAL_ENTRY) == DEAL_ENTRY_IN)
      {
         if(HistoryDealGetInteger(deal, DEAL_MAGIC) == Magic) return 0;
         continue;
      }
      if(HistoryDealGetInteger(deal, DEAL_REASON) == DEAL_REASON_SL)
         return (datetime)HistoryDealGetInteger(deal, DEAL_TIME);
      return 0;
   }
   return 0;
}

double Lots(double price)
{
   double tickSize = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tickValue = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double lotStep = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double smallest = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   if(tickSize <= 0 || tickValue <= 0 || lotStep <= 0 || price <= 0) return 0;
   double oneLot = price / tickSize * tickValue;                        // value of one lot in the account's money
   double lots = MathFloor(AccountInfoDouble(ACCOUNT_EQUITY) * Size / oneLot / lotStep + 0.000001) * lotStep;
   if(lots < smallest)                                                  // never round up: that would be a bigger risk
   {
      Say("Account too small. With Size " + DoubleToString(Size, 2) + " it needs at least "
          + DoubleToString(smallest * oneLot / Size, 0) + " " + AccountInfoString(ACCOUNT_CURRENCY));
      return 0;
   }
   return NormalizeDouble(MathMin(lots, SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX)), 8);
}

void OnTick()
{
   MqlTick tick;
   if(!SymbolInfoTick(_Symbol, tick) || tick.ask <= 0 || tick.bid <= 0) return;
   ulong mine = 0;
   bool other = false;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0 || PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if(PositionGetInteger(POSITION_MAGIC) == Magic) mine = ticket;
      else other = true;
   }

   double equity = AccountInfoDouble(ACCOUNT_EQUITY), high = equity;
   if(GlobalVariableCheck(Key("high"))) high = MathMax(high, GlobalVariableGet(Key("high")));
   GlobalVariableSet(Key("high"), high);
   if(equity <= high * (1 - MaxDrop / 100)) GlobalVariableSet(Key("off"), 1);
   bool off = GlobalVariableCheck(Key("off"));

   datetime now = TimeCurrent();
   if(now - lastTry < 60) return;                                       // look once a minute
   lastTry = now;
   if(off)
   {
      if(mine != 0) trade.PositionClose(mine);
      Say("Stopped after losing " + DoubleToString(MaxDrop, 0) + "%. To start again, press F3 in MetaTrader and delete the GoldTrend variables.");
      return;
   }
   if(now - iTime(_Symbol, PERIOD_D1, 0) < 7200) return;                // not in the expensive first hours of the day
   if(mine != 0)
   {
      if(Trend(0) == 0) { if(trade.PositionClose(mine)) Say("The trend turned down: gold sold"); }
      else Say("Trend up: holding gold");
      return;
   }
   if(other && AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
   { Say("Waiting: you have your own gold position on this account"); return; }
   int up = Trend(Stopped());
   if(up < 0) { Say("Waiting for enough daily prices"); return; }
   if(up == 0) { Say("No uptrend: waiting"); return; }
   if(tick.ask - tick.bid > tick.ask * 0.001) { Say("Waiting: the broker's spread is too wide"); return; }
   double lots = Lots(tick.ask);
   if(lots <= 0) return;
   double stop = NormalizeDouble(tick.ask * (1 - StopPct / 100), (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS));
   if(trade.Buy(lots, _Symbol, 0, stop) && (trade.ResultRetcode() == TRADE_RETCODE_DONE || trade.ResultRetcode() == TRADE_RETCODE_DONE_PARTIAL))
      Say("Uptrend: bought " + DoubleToString(lots, 2) + " lots of gold");
   else
      Say("The order was refused: " + trade.ResultRetcodeDescription());
}
