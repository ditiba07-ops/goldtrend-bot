// Gold martingale for MetaTrader 5, DEMO ACCOUNTS ONLY. The same rules as martingale_backtest.py, where they lose money.
// With nothing open it bets against the last hour's move. Each time the price goes Step further against it, it adds a
// bigger position. It closes everything at Target beyond the average price, or after losing BasketStop of the account.
// Attach to a gold chart (XAUUSD). Needs a "hedging" account.
#property version "1.00"
#include <Trade/Trade.mqh>

input double StartSize  = 0.4;    // First position / account value (0.4 = 0.01 lot per ~$10,000)
input double Multiplier = 1.5;    // Each added position is this many times bigger (classic martingale: 2)
input double StepPct    = 0.3;    // Add after this % move against the last position
input double TargetPct  = 0.2;    // Close everything this % beyond the average price
input int    MaxLevels  = 5;      // Most positions in one basket (classic: 8)
input double BasketStop = 3.0;    // Close everything after losing this % of the balance (0 = never, blows up)
input long   Magic      = 990101; // Marks this robot's positions

CTrade   trade;
bool     closing = false;
datetime lastTry = 0;

struct Basket { int count; int side; double lots, average, lastPrice, profit; };

int OnInit()
{
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE) != ACCOUNT_TRADE_MODE_DEMO && !MQLInfoInteger(MQL_TESTER))
   { Alert("GoldMartingale runs on demo accounts only"); return INIT_FAILED; }
   if(AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
   { Alert("GoldMartingale needs a hedging account"); return INIT_FAILED; }
   if(StartSize <= 0 || Multiplier < 1 || StepPct <= 0 || TargetPct <= 0 || MaxLevels < 1 || BasketStop < 0)
      return INIT_PARAMETERS_INCORRECT;
   trade.SetExpertMagicNumber(Magic);
   trade.SetTypeFillingBySymbol(_Symbol);
   return INIT_SUCCEEDED;
}

// Everything is read back from the open positions, so a restart continues the same basket.
Basket ReadBasket()
{
   Basket b;
   b.count = 0; b.side = 0; b.lots = 0; b.average = 0; b.lastPrice = 0; b.profit = 0;
   long newest = -1;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0 || PositionGetString(POSITION_SYMBOL) != _Symbol || PositionGetInteger(POSITION_MAGIC) != Magic)
         continue;
      double lots = PositionGetDouble(POSITION_VOLUME), price = PositionGetDouble(POSITION_PRICE_OPEN);
      b.count++;
      b.side = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? 1 : -1;
      b.average += lots * price;
      b.lots += lots;
      b.profit += PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
      long opened = PositionGetInteger(POSITION_TIME_MSC);
      if(opened > newest) { newest = opened; b.lastPrice = price; }
   }
   if(b.lots > 0) b.average /= b.lots;
   return b;
}

void CloseAll()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket != 0 && PositionGetString(POSITION_SYMBOL) == _Symbol && PositionGetInteger(POSITION_MAGIC) == Magic)
         trade.PositionClose(ticket);
   }
}

// level 0 is the first position. Returns 0 when the account is too small.
double Lots(int level, double price)
{
   double tickSize = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tickValue = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double lotStep = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double smallest = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   if(tickSize <= 0 || tickValue <= 0 || lotStep <= 0 || price <= 0) return 0;
   double oneLot = price / tickSize * tickValue;            // value of one lot in the account's money
   double wanted = AccountInfoDouble(ACCOUNT_BALANCE) * StartSize / oneLot * MathPow(Multiplier, level);
   if(wanted < 0.75 * smallest)
   { Print("Account too small: wants ", wanted, " lots, the smallest is ", smallest); return 0; }
   double lots = MathMax(smallest, MathRound(wanted / lotStep) * lotStep);
   return NormalizeDouble(MathMin(lots, SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX)), 8);
}

void Open(int side, int level, double price)
{
   double lots = Lots(level, price);
   if(lots <= 0) return;
   bool sent = side > 0 ? trade.Buy(lots, _Symbol) : trade.Sell(lots, _Symbol);
   if(!sent) Print("Order failed: ", trade.ResultRetcodeDescription());
}

void OnTick()
{
   MqlTick tick;
   if(!SymbolInfoTick(_Symbol, tick)) return;
   Basket b = ReadBasket();
   if(closing)
   {
      if(b.count > 0) { CloseAll(); return; }
      closing = false;
   }
   datetime bar = iTime(_Symbol, PERIOD_M5, 0);
   if(b.count == 0)
   {
      if(bar == 0 || bar == lastTry) return;                // one try per 5-minute candle
      double now = iClose(_Symbol, PERIOD_M5, 1), hourAgo = iClose(_Symbol, PERIOD_M5, 13);
      if(now <= 0 || hourAgo <= 0) return;
      lastTry = bar;
      int side = now < hourAgo ? 1 : -1;
      Open(side, 0, side > 0 ? tick.ask : tick.bid);
      return;
   }
   double exitPrice = b.side > 0 ? tick.bid : tick.ask;
   double entryPrice = b.side > 0 ? tick.ask : tick.bid;
   bool won = b.side * (exitPrice - b.average * (1 + b.side * TargetPct / 100)) >= 0;
   bool lost = BasketStop > 0 && b.profit <= -AccountInfoDouble(ACCOUNT_BALANCE) * BasketStop / 100;
   if(won || lost) { closing = true; CloseAll(); return; }
   if(b.count < MaxLevels && b.side * (b.lastPrice * (1 - b.side * StepPct / 100) - entryPrice) >= 0 && bar != lastTry)
   {
      int before = b.count;
      Open(b.side, b.count, entryPrice);
      Basket after = ReadBasket();
      if(after.count == before) lastTry = bar;              // refused: wait for the next candle
   }
}
