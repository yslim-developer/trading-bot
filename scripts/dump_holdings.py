"""보유 종목 티커만 data/holdings/latest.json 에 쓴다 (orchestrator 가 매일 매매 후 쓰는 것과 같은 내용).

처음 한 번 채우거나 수동으로 갱신할 때 쓴다. .env 의 Toss 설정을 쓰지만 수량/금액/계좌/비밀값은 출력하지 않는다.
    python scripts/dump_holdings.py   (저장소 루트에서 실행)
"""

import os
import sys

sys.path.insert(0, ".")
from orchestrator.config import load_config
from orchestrator.signal_file import held_symbols, write_holdings
from orchestrator.toss_client import TossClient

if __name__ == "__main__":
    config = load_config()
    symbols = held_symbols(TossClient(config.toss_client_id, config.toss_client_secret).get_holdings())
    print(os.path.abspath(write_holdings(symbols)), " ".join(symbols))
