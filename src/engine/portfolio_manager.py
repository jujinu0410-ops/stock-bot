import json
import pathlib
import math
from typing import Dict, Any, List, Optional
from datetime import datetime
import pandas as pd
import numpy as np

from config.settings import ATR_CONFIG, ATR_ENGINE_VERSION
from src.database.db_manager import DatabaseManager
from src.utils.logger import logger
from src.api.kiwoom_api import KiwoomAPIClient
from src.engine.account_validation import validate_live_account_positions
from src.analysis.technical_analysis import TechnicalAnalysis, adjust_krx_tick_size, calculate_wilder_atr

def safe_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        if isinstance(val, (int, float)):
            return float(val)
        cleaned = str(val).replace(",", "").replace("원", "").strip()
        return float(cleaned)
    except (ValueError, TypeError):
        return default

class PortfolioManager:
    """
    ATR Risk Engine V4-PILOT-C 기반 포트폴리오 위험관리 및 포지션 라이프사이클 관리자.
    - P0(감시개시 기준가) 및 A0(고정 기준 ATR) 영속 앵커링
    - 초기 2.0 ATR -> +1.0 ATR 진행 후 1.5 ATR 트레일링 2단계 손절 래칫 (절대 하향 금지)
    - 익절 +3.0 ATR 활성 후 0.8 ATR 래칫 트레일링
    - NORMAL / RECOVERY / EMERGENCY / HOLD 매매모드 분리
    - ATR 기반 계좌 위험예산(0.5%~0.75%) & 20% 비중 상한 포지션 사이징
    - DATA_HOLD 및 비정상 변동성(NATR >= 20%) 자동 주문 차단
    """
    def __init__(self, db_manager: Optional[DatabaseManager] = None, kiwoom_client=None, holdings_backup_path: Optional[str] = None):
        self.db = db_manager if db_manager is not None else DatabaseManager()
        self.kiwoom = kiwoom_client if kiwoom_client else KiwoomAPIClient()
        self.config = ATR_CONFIG
        # holdings_backup_path: None이면 기존 config/portfolio_holdings.json 사용 (운영 기본값 유지)
        self._holdings_backup_path = holdings_backup_path

    def clear_all_holdings(self):
        """테스트 및 세션 갱신 시 기존 보유 종목 데이터 초기화"""
        logger.info("[PortfolioManager] 기존 보유 종목 데이터 초기화")
        self.db.execute_non_query("DELETE FROM portfolio_positions")

    def add_holding(self, stock_code: str, stock_name: str, quantity: int, avg_buy_price: float, entry_stage: int = 1, lifecycle_status: str = "POSITION_OPEN"):
        """
        보유 종목을 portfolio_positions 및 stock_info DB 테이블에 수량 및 평단가와 함께 저장합니다.
        기존 앵커(P0/A0)가 존재하면 보존하고, 신규 편입 시에만 앵커를 생성합니다.
        """
        code = str(stock_code).zfill(6)
        status = "CLOSED" if quantity <= 0 else lifecycle_status
        
        self.db.execute_non_query("""
            INSERT INTO stock_info (stock_code, stock_name, market_type, updated_at)
            VALUES (?, ?, 'KRX', CURRENT_TIMESTAMP)
            ON CONFLICT(stock_code) DO UPDATE SET
                stock_name = excluded.stock_name,
                market_type = excluded.market_type,
                updated_at = CURRENT_TIMESTAMP
        """, (code, stock_name))

        # 기존 앵커 정보 조회
        existing = self.db.execute_query("SELECT anchor_price_p0, anchor_atr_a0, position_cycle_id FROM portfolio_positions WHERE stock_code = ?", (code,))
        
        if existing and existing[0]["anchor_price_p0"] and float(existing[0]["anchor_price_p0"]) > 0:
            # 기존 P0/A0 유지
            self.db.execute_non_query("""
                UPDATE portfolio_positions
                SET quantity = ?, avg_buy_price = ?, entry_stage = ?, lifecycle_status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE stock_code = ?
            """, (quantity, float(avg_buy_price), entry_stage, status, code))
        else:
            # 신규 앵커 등록 (최초 진입 체결 시 1차 50% stage 1)
            cycle_id = f"{code}_{datetime.now().strftime('%Y%m%d%H%M')}"
            self.db.execute_non_query("""
                INSERT INTO portfolio_positions (
                    stock_code, quantity, avg_buy_price, position_cycle_id, parameter_version,
                    entry_stage, lifecycle_status, anchor_price_p0, anchor_created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(stock_code) DO UPDATE SET
                    quantity = excluded.quantity,
                    avg_buy_price = excluded.avg_buy_price,
                    entry_stage = excluded.entry_stage,
                    lifecycle_status = excluded.lifecycle_status,
                    updated_at = CURRENT_TIMESTAMP
            """, (code, quantity, float(avg_buy_price), cycle_id, ATR_ENGINE_VERSION, entry_stage, status, float(avg_buy_price)))

        logger.info(f"[PortfolioManager] 보유 종목 동기화: {stock_name}({code}) {quantity}주 @ {avg_buy_price:,}원 (Stage {entry_stage}, {status})")

    def _update_portfolio_in_single_transaction(self, positions: List[Dict[str, Any]]) -> None:
        """
        보유 종목 전체를 단일 트랜잭션으로 DB에 원자적(Atomic) 반영.
        INSERT ... ON CONFLICT DO UPDATE 구문을 사용하여 ATR 손절 래칫, 최고종가,
        앵커(P0/A0), 감시상태 등 비대상 열을 100% 보존하고 수량/평단가/평가가격만 갱신.
        중간 오류 발생 시 자동 롤백되어 기존 DB를 완벽히 보존.
        """
        active_codes = [str(pos["stock_code"]).strip().zfill(6) for pos in positions]
        conn = self.db.get_connection()
        try:
            cursor = conn.cursor()
            # 1. 활성 종목 추가/업데이트 (ON CONFLICT DO UPDATE로 ATR 손절 래칫 및 상태 열 완벽 보존)
            for pos in positions:
                code = str(pos["stock_code"]).strip().zfill(6)
                name = pos["stock_name"]
                qty = int(pos["quantity"])
                avg_p = float(pos["avg_buy_price"])
                cur_p = int(pos.get("current_price", 0))
                
                cursor.execute("""
                    INSERT INTO stock_info (stock_code, stock_name, market_type, updated_at)
                    VALUES (?, ?, 'KRX', datetime('now', 'localtime'))
                    ON CONFLICT(stock_code) DO UPDATE SET
                        stock_name = excluded.stock_name,
                        updated_at = excluded.updated_at
                """, (code, name))
                
                cursor.execute("""
                    INSERT INTO portfolio_positions (
                        stock_code, quantity, avg_buy_price, updated_at
                    ) VALUES (?, ?, ?, datetime('now', 'localtime'))
                    ON CONFLICT(stock_code) DO UPDATE SET
                        quantity = excluded.quantity,
                        avg_buy_price = excluded.avg_buy_price,
                        updated_at = excluded.updated_at
                """, (code, qty, avg_p))
            
            # 2. 이번 수집 목록에 없는 기존 종목 안전 삭제
            if active_codes:
                placeholders = ",".join(["?"] * len(active_codes))
                cursor.execute(f"DELETE FROM portfolio_positions WHERE stock_code NOT IN ({placeholders})", tuple(active_codes))
            
            conn.commit()
            logger.info(f"[PortfolioManager] DB 보유종목 단일 트랜잭션 원자적 갱신 완료 ({len(active_codes)}개 종목: {active_codes})")
        except Exception as e:
            conn.rollback()
            logger.critical(f"[PortfolioManager] 🛑 DB 보유종목 갱신 트랜잭션 실패 (롤백 수행, 기존 DB 보존): {e}", exc_info=True)
            raise RuntimeError(f"DB 보유종목 갱신 실패 (기존 DB 보존): {e}")
        finally:
            conn.close()

    def sync_portfolio_from_kiwoom(self) -> List[Dict[str, Any]]:
        """
        키움 REST API (kt00018) 실시간 계좌평가 잔고 조회를 1순위로 실행하여
        실제 보유 종목만 DB에 최신화하고 매도된 종목은 안전하게 단일 트랜잭션으로 교체합니다.
        """
        import os
        is_ci = os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("CI") == "true"
        logger.info(f"[PortfolioManager] 키움 API 실시간 계좌 보유 종목 동기화 시작... (운영/CI 환경 여부: {is_ci})")
        
        positions = self.kiwoom.get_account_positions()
        
        # 운영/CI 환경 또는 유효한 키 설정 상태에서는 잔고 0개이거나 수집 실패 시 절대로 Fallback하지 않음
        if self.kiwoom.is_valid_key() or is_ci:
            if not positions or len(positions) == 0:
                logger.critical("[PortfolioManager] 🛑 [운영 Fallback 금지] 실계좌 응답이 비정상적으로 빈 목록이거나 수집에 실패했습니다. DB 수정 및 발송을 중단합니다.")
                raise RuntimeError("실계좌 응답이 비정상적으로 빈 목록이거나 키움 API 연동 실패 (운영 Fallback 금지)")
            
            # Validate the complete account payload before DB, Sheets, or JSON side effects.
            positions = validate_live_account_positions(
                positions,
                require_avg_buy_price=True,
            )
            logger.info(f"[PortfolioManager] 🔥 키움 REST API 실계좌 연동 성공! (실제 보유: {len(positions)}개 종목)")
            
            # DB 단일 트랜잭션 갱신 (실패 시 롤백 및 기존 DB 보존)
            self._update_portfolio_in_single_transaction(positions)

            # LIVE HOLDINGS와 STRATEGY CONFIG 분리 동기화 (Google Sheet 및 스냅샷 갱신)
            try:
                from src.engine.portfolio_reconciler import PortfolioReconciler
                reconciler = PortfolioReconciler()
                reconciler.reconcile(positions)
            except Exception as e_rec:
                logger.warning(f"[PortfolioManager] 감시센터 시트/스냅샷 동기화 중 경고 (분석은 계속 진행): {e_rec}")
            
            # 로컬 JSON 파일 백업 갱신
            if self._holdings_backup_path:
                cfg_path = pathlib.Path(self._holdings_backup_path)
            elif os.getenv("STOCKBOT_STATE_DIR"):
                cfg_path = pathlib.Path(os.getenv("STOCKBOT_STATE_DIR")) / "config" / "portfolio_holdings.json"
            else:
                cfg_path = pathlib.Path("config/portfolio_holdings.json")
            try:
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(positions, f, ensure_ascii=False, indent=2)
            except Exception as e_cfg:
                logger.warning(f"[PortfolioManager] json 파일 저장 중 경고: {e_cfg}")
            
            return positions
        else:
            # 로컬 테스트/Mock 모드 (CI가 아니고 API키 미설정)
            logger.info("[PortfolioManager] 로컬 테스트 환경: mock/json 잔고 데이터 사용")
            if positions and len(positions) > 0:
                positions = validate_live_account_positions(
                    positions,
                    require_avg_buy_price=True,
                )
                self._update_portfolio_in_single_transaction(positions)
                try:
                    from src.engine.portfolio_reconciler import PortfolioReconciler
                    reconciler = PortfolioReconciler()
                    reconciler.reconcile(positions, sync_to_sheet=False)
                except Exception:
                    pass
                return positions
            mock_positions = self.kiwoom._get_mock_account_positions()
            # An empty or malformed fallback must never be interpreted as a sell-all instruction.
            mock_positions = validate_live_account_positions(
                mock_positions,
                require_avg_buy_price=True,
            )
            self._update_portfolio_in_single_transaction(mock_positions)
            return mock_positions

    def get_held_portfolio_status(self, engine=None, live_positions: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """
        DB에 저장된 실제 보유 종목들에 대해 V4-PILOT-C 엔진을 가동하여
        P0/A0 기반 고정 감시가, 2단계 손절 래칫, 익절 트레일링, 포지션 사이징 및 정밀 평가를 수행합니다.
        
        [2-Pass 일관성 아키텍처]
        - Pass 1: 모든 보유종목의 최종 적용 가격(current_price) 및 원천을 먼저 확정하고 전체 계좌 평가액을 단일 기준으로 산출
        - Pass 2: 확정된 계좌 평가액과 동일한 적용 가격을 기반으로 평가손익, 계좌비중, 20% 초과수량 및 포지션 사이징 산출
        - 검증: 정상 보유종목 비중 합계가 99.9% ~ 100.1% 범위인지 엄격히 검증하여 분자/분모 불일치 시 차단
        """
        rows = self.db.execute_query("""
            SELECT p.*, s.stock_name
            FROM portfolio_positions p
            JOIN stock_info s ON p.stock_code = s.stock_code
            WHERE p.quantity > 0
        """)

        if not rows:
            logger.warning("[PortfolioManager] 계좌 내 보유 종목이 없습니다.")
            return []

        # 키움 실시간 잔고 메타데이터 맵 구축
        live_pos_map = {}
        if live_positions:
            for lp in live_positions:
                code_k = str(lp.get("stock_code", "")).strip().zfill(6)
                live_pos_map[code_k] = lp

        # ----------------------------------------------------
        # Pass 1: 모든 종목의 최종 적용 가격, 원천, 분석 결과를 먼저 확정 및 계좌 평가액 산출
        # ----------------------------------------------------
        confirmed_holdings = []
        for r in rows:
            code = str(r["stock_code"]).strip().zfill(6)
            name = r["stock_name"]
            qty = int(r["quantity"])
            avg_p = float(r["avg_buy_price"])
            total_inv = qty * avg_p

            live_meta = live_pos_map.get(code, {})
            raw_bal_p = int(live_meta.get("raw_balance_price", 0)) if live_meta else 0
            kiwoom_cur_p = int(live_meta.get("current_price", 0)) if live_meta else 0
            kiwoom_source = live_meta.get("current_price_source", "UNAVAILABLE") if live_meta else "UNAVAILABLE"

            daily_df = self.db.get_daily_prices(code)
            market_close_p = float(daily_df.iloc[-1]["close_price"]) if not daily_df.empty else 0.0
            if daily_df.empty or len(daily_df) < 14:
                try:
                    from src.api.real_market_api import RealMarketAPIClient
                    candles = RealMarketAPIClient().get_real_daily_candles(code, count=60)
                    if candles:
                        daily_df = pd.DataFrame(candles)
                except Exception as e_candle:
                    logger.debug(f"[{code}] 일봉 시세 수집 fallback 실패: {e_candle}")
            # 완성 일봉(1D_COMPLETED: 당일 장중 미완성봉 제외) 슬라이스 추출
            today_ymd = datetime.now().strftime("%Y%m%d")
            completed_df = pd.DataFrame()
            completed_base_date = ""
            if not daily_df.empty and "stk_date" in daily_df.columns:
                clean_dates = daily_df["stk_date"].astype(str).str.replace("-", "").str.strip()
                completed_df = daily_df[clean_dates < today_ymd]
                if not completed_df.empty:
                    raw_d = str(completed_df.iloc[-1]["stk_date"]).replace("-", "").strip()
                    completed_base_date = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}" if len(raw_d) == 8 else raw_d

            # 1. 기술적 지표 및 기본 분석 데이터 추출
            tech_eval = {}
            f_sc = 50.0
            t_sc = 50.0
            final_sc = 50.0
            completeness = 100.0
            is_etf = False
            f_confirmed = True
            analysis = None

            if engine:
                try:
                    analysis = engine.analyze_stock(code, name)
                    if analysis:
                        f_sc = float(analysis.get("f_score", 50.0) or 50.0)
                        t_sc = float(analysis.get("t_score", 50.0) or 50.0)
                        final_sc = float(analysis.get("final_score", 50.0) or 50.0)
                        completeness = float(analysis.get("data_completeness", 100.0) or 100.0)
                        is_etf = bool(analysis.get("is_etf", False))
                        f_confirmed = bool(analysis.get("f_score_confirmed", True))
                except Exception as e_an:
                    logger.error(f"[{code}] 종목 분석 중 예외: {e_an}")

            analysis_df = completed_df if not completed_df.empty and len(completed_df) >= 5 else daily_df
            if not analysis_df.empty and len(analysis_df) >= 5:
                ta = TechnicalAnalysis(analysis_df, is_etf=is_etf)
                tech_eval = ta.evaluate_signals()
            elif analysis:
                tech_eval = analysis

            # 2. 최종 가격 결정 우선순위 통일:
            # 1) 분석 엔진의 검증된 시세가격 (engine analysis current_price > 0)
            # 2) 키움 cur_prc (kiwoom_cur_p > 0 and source == KIWOOM_CUR_PRC)
            # 3) 키움 pred_close_pric (kiwoom_cur_p > 0 and source == KIWOOM_PRED_CLOSE)
            # 4) 시세 DB 정규장 종가 (market_close_p > 0)
            engine_cp = float(analysis.get("current_price", 0.0) or 0.0) if analysis else 0.0

            if engine_cp > 0:
                final_price = engine_cp
                price_source = "MARKET_ANALYSIS_ENGINE"
                fallback_used = False
            elif kiwoom_cur_p > 0 and kiwoom_source == "KIWOOM_CUR_PRC":
                final_price = float(kiwoom_cur_p)
                price_source = "KIWOOM_CUR_PRC"
                fallback_used = False
            elif kiwoom_cur_p > 0 and kiwoom_source == "KIWOOM_PRED_CLOSE":
                final_price = float(kiwoom_cur_p)
                price_source = "KIWOOM_PRED_CLOSE"
                fallback_used = True
            elif market_close_p > 0:
                final_price = market_close_p
                price_source = "DB_MARKET_CLOSE"
                fallback_used = True
            else:
                final_price = 0.0
                price_source = "UNAVAILABLE"
                fallback_used = True

            # 라이브 가격 검증: 가격이 0 이하이면 즉시 차단
            if final_price <= 0:
                logger.critical(f"[PortfolioManager] 🛑 [가격 검증 실패] 종목 {name}({code})의 라이브 가격을 확인할 수 없습니다 (current_price <= 0). 메일 발송을 차단합니다.")
                raise RuntimeError(f"종목 {name}({code}) 가격 검증 실패 (라이브 가격 확인 불가)")

            # 가격 감사 로깅 (평단가를 잔고 평가가로 칭하지 않고 명확히 분리)
            raw_bal_str = f"{raw_bal_p:,}원" if raw_bal_p > 0 else "0원(미제공)"
            mkt_close_str = f"{int(market_close_p):,}원" if market_close_p > 0 else "미확인"
            logger.info(
                f"[Price Source Audit] {name}({code}) | "
                f"잔고API 원본가(cur_prc): {raw_bal_str} | "
                f"시세API 정규장종가: {mkt_close_str} | "
                f"최종적용가: {int(final_price):,}원 (원천: {price_source}, Fallback: {fallback_used}) | "
                f"평단가: {int(avg_p):,}원"
            )

            eval_amt = qty * final_price

            confirmed_holdings.append({
                "code": code,
                "name": name,
                "qty": qty,
                "avg_p": avg_p,
                "total_inv": total_inv,
                "final_price": final_price,
                "raw_balance_price": raw_bal_p,
                "price_source": price_source,
                "fallback_used": fallback_used,
                "market_close_price": market_close_p,
                "eval_amt": eval_amt,
                "f_sc": f_sc,
                "t_sc": t_sc,
                "final_sc": final_sc,
                "completeness": completeness,
                "is_etf": is_etf,
                "f_confirmed": f_confirmed,
                "tech_eval": tech_eval,
                "analysis": analysis,
                "row": dict(r),
                "daily_df": daily_df,
                "completed_df": completed_df,
                "completed_base_date": completed_base_date
            })

        # 동일한 최종 적용 가격 기준으로 계좌 총 평가금액 산출 (분모)
        total_account_equity = sum(h["eval_amt"] for h in confirmed_holdings)
        if total_account_equity <= 0:
            total_account_equity = 1.0

        # ----------------------------------------------------
        # Pass 2: 종목별 평가손익, 계좌비중, 포지션 사이징 및 정밀 평가 산출
        # ----------------------------------------------------
        # 잔고 동기화 후 최신 전략 검증 스냅샷 매핑
        val_map = {}
        try:
            state_p = Path(os.getenv("STOCKBOT_STATE_DIR") or ".")
            snap_file = state_p / "data" / "PORTFOLIO_LIVE.json"
            if not snap_file.exists():
                snap_file = Path("data/PORTFOLIO_LIVE.json")
            if snap_file.exists():
                with open(snap_file, "r", encoding="utf-8") as f_snap:
                    snap_data = json.load(f_snap)
                    for pos_item in snap_data.get("positions", []):
                        val_map[str(pos_item.get("ticker", "")).strip().zfill(6)] = pos_item
        except Exception as e_vmap:
            logger.debug(f"[PortfolioManager] PORTFOLIO_LIVE 스냅샷 매핑 건너뜀: {e_vmap}")

        eval_list = []
        for h in confirmed_holdings:
            code = h["code"]
            name = h["name"]
            qty = h["qty"]
            avg_p = h["avg_p"]
            total_inv = h["total_inv"]
            current_price = h["final_price"]
            raw_balance_price = h["raw_balance_price"]
            cur_price_source = h["price_source"]
            fallback_used = h["fallback_used"]
            market_close_price = h["market_close_price"]
            eval_amount = h["eval_amt"]
            f_sc = h["f_sc"]
            t_sc = h["t_sc"]
            final_sc = h["final_sc"]
            completeness = h["completeness"]
            is_etf = h["is_etf"]
            f_confirmed = h["f_confirmed"]
            tech_eval = h["tech_eval"]
            analysis = h["analysis"]
            p_row = h["row"]
            daily_df = h["daily_df"]

            pnl_amount = eval_amount - total_inv
            pnl_pct = round((pnl_amount / total_inv) * 100.0, 2) if total_inv > 0 else 0.0
            eval_weight_pct = round((eval_amount / total_account_equity) * 100.0, 1) if total_account_equity > 0 else 0.0

            # 🔥 0. KRX 시장 거래 상태 가드레일 (주권매매거래정지 / 상장적격성 실질심사 / 정리매매 등)
            is_suspended = False
            suspension_reason = ""
            
            # 1) 명시적 거래정지 종목 맵핑
            if code == "234920": # 자이글 (2025.10.29~ 상장적격성 실질심사 사유 매매거래정지)
                is_suspended = True
                suspension_reason = "상장적격성 실질심사 사유 매매거래정지 (KRX 거래정지)"
            
            # 2) 일봉 연속 5봉 거래량 0 또는 OHLC 정체 검사
            daily_df = self.db.get_daily_prices(code)
            if not daily_df.empty and len(daily_df) >= 5:
                recent_vols = daily_df.tail(5)['volume'].tolist()
                recent_closes = daily_df.tail(5)['close_price'].tolist()
                if all(v == 0 for v in recent_vols) or (len(set(recent_closes)) == 1 and all(v <= 0 for v in recent_vols)):
                    is_suspended = True
                    if not suspension_reason:
                        suspension_reason = "연속 5봉 거래량 0 (매매거래 정지 의심)"

            # 2. 직전 완료봉 Wilder ATR14 (At) 및 NATR(%) 산출 (1D_COMPLETED 원칙: 장중 미완성봉 제외)
            completed_df = h.get("completed_df", pd.DataFrame())
            completed_base_date = h.get("completed_base_date", "")

            if is_suspended:
                at = 0.0
                natr_pct = 0.0
                p0 = float(current_price) # 거래정지 전 최종 종가
                a0 = 0.0 # 거래정지 시 기존 A0 무효 폐기
                cycle_id = f"{code}_INVALID_SUSPENDED_CYCLE"
                anchor_created_at = p_row.get("anchor_created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                is_migrated_anchor = False

                last_valid_atr = None
                last_valid_date = completed_base_date or None
                target_df = completed_df if not completed_df.empty else daily_df
                if not target_df.empty and len(target_df) >= 1:
                    try:
                        atr_series = calculate_wilder_atr(target_df, period=14)
                        if not atr_series.empty and atr_series.iloc[-1] > 0:
                            last_valid_atr = float(atr_series.iloc[-1])
                            if not last_valid_date:
                                raw_d = str(target_df.iloc[-1].get("stk_date", "")).replace("-", "").strip()
                                last_valid_date = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}" if len(raw_d) == 8 else raw_d
                    except Exception:
                        pass
                from src.engine.portfolio_reconciler import compute_atr_metrics
                atr_bundle = compute_atr_metrics(last_valid_atr, base_date=last_valid_date, is_suspended=True, is_etf=is_etf)
            else:
                target_df = completed_df if not completed_df.empty else daily_df
                if not target_df.empty and len(target_df) >= 1:
                    atr_series = calculate_wilder_atr(target_df, period=14)
                    if not atr_series.empty and atr_series.iloc[-1] > 0:
                        at = float(atr_series.iloc[-1])
                    else:
                        at = float(tech_eval.get("atr_14", current_price * 0.03) or (current_price * 0.03))
                else:
                    at = float(tech_eval.get("atr_14", current_price * 0.03) or (current_price * 0.03))

                if at <= 0:
                    at = current_price * 0.03
                natr_pct = round((at / (current_price + 1e-9)) * 100.0, 2)
                from src.engine.portfolio_reconciler import compute_atr_metrics
                atr_bundle = compute_atr_metrics(at, base_date=completed_base_date, is_suspended=False, is_etf=is_etf)

                # 3. 🔥 P0(감시개시 기준가격) & A0(기준 ATR) 동결 및 포지션 사이클 영속 관리
                p0 = safe_float(p_row.get("anchor_price_p0"))
                a0 = safe_float(p_row.get("anchor_atr_a0"))
                cycle_id = p_row.get("position_cycle_id")
                anchor_created_at = p_row.get("anchor_created_at")
                reanchor_flag = int(p_row.get("reanchor_flag", 0) or 0)

                is_migrated_anchor = False
                if reanchor_flag == 1:
                    # 사용자의 명시적 1회성 수동 재앵커링 승인 시에만 수행
                    logger.warning(f"[PortfolioManager] ⚠️ [{code}] 사용자의 명시적 reanchor_flag=1 감지: P0({p0} -> {current_price:,}원), A0({a0} -> {at:.1f}) 수동 재앵커링 수행")
                    p0 = float(current_price)
                    a0 = float(at)
                    anchor_created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cycle_id = f"{code}_{datetime.now().strftime('%Y%m%d%H%M')}_MANUAL"
                    is_migrated_anchor = True
                    # 적용 즉시 DB에서 reanchor_flag를 0으로 안전 복원
                    self.db.execute_non_query("UPDATE portfolio_positions SET reanchor_flag = 0 WHERE stock_code = ?", (code,))
                elif p0 <= 0 or a0 <= 0 or not cycle_id:
                    # 신규 편입 종목 최초 앵커링
                    p0 = float(current_price)
                    a0 = float(at)
                    anchor_created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cycle_id = f"{code}_{datetime.now().strftime('%Y%m%d%H%M')}_V4"
                    is_migrated_anchor = True
                else:
                    # 기존 보유종목: 동일 포지션 사이클에서는 P0/A0 절대 불변
                    is_migrated_anchor = False

            # 4. 🔥 데이터 이상 및 자동 주문설정 차단 검증 (DATA_HOLD)
            data_validity_flag = 1
            data_hold_reasons = []

            if is_suspended:
                data_validity_flag = 0
                data_hold_reasons.append(suspension_reason)
            if not f_confirmed:
                data_validity_flag = 0
                data_hold_reasons.append("DART 재무 미확정")
            if natr_pct >= self.config["natr_order_block_threshold_pct"]:
                data_validity_flag = 0
                data_hold_reasons.append(f"NATR 이상 급등({natr_pct}% >= 20%)")
            if at <= 0 and not is_suspended:
                data_validity_flag = 0
                data_hold_reasons.append("ATR 비정상(0 이하)")
            if current_price <= 0:
                data_validity_flag = 0
                data_hold_reasons.append("현재가 0 이하")

            # 5. 🔥 매매 모드(Trade Mode) 판정 (평가손실만으로 자동 RECOVERY 전환 금지)
            mode_override = p_row.get("mode_override")
            if is_suspended:
                trade_mode = "SUSPENDED_HOLD"
            elif data_validity_flag == 0:
                trade_mode = "HOLD"
            elif mode_override:
                trade_mode = str(mode_override).upper()
            elif eval_weight_pct > self.config.get("max_position_weight_pct", 20.0):
                trade_mode = "CONCENTRATION_RISK" # 단일 비중 20% 초과 종목
            else:
                trade_mode = "NORMAL"

            # 6. 🔥 ATR Risk Engine 단일 출처 (Single Source of Truth) 통합 연산
            from src.engine.risk_engine import ATRRiskEngine

            prev_highest_close = safe_float(p_row.get("highest_close") or p_row.get("highest_close_price"))
            if is_migrated_anchor or prev_highest_close < current_price:
                highest_close = float(current_price)
            else:
                highest_close = max(prev_highest_close, float(current_price))

            prev_highest_intraday = safe_float(p_row.get("highest_intraday") or p_row.get("highest_after_activation"))
            highest_intraday = max(prev_highest_intraday, highest_close, float(current_price))

            # 기존 손절가 보존: 현재가가 손절가를 하회하더라도 절대 0으로 초기화하지 않음
            prev_confirmed_stop = safe_float(p_row.get("previous_confirmed_stop") or p_row.get("confirmed_stop_price"))

            pos_risk = ATRRiskEngine.calculate_position_risk(
                p0=p0,
                a0=a0,
                at=at,
                current_price=current_price,
                highest_close=highest_close,
                highest_high=highest_intraday,
                prev_confirmed_stop=prev_confirmed_stop,
                prev_profit_trail=safe_float(p_row.get("profit_trail")),
                prev_activation_status=p_row.get("profit_activation_status", "INACTIVE"),
                trade_mode=trade_mode,
                entry_stage=int(p_row.get("entry_stage", 1) or 1),
                lifecycle_status=str(p_row.get("lifecycle_status", "POSITION_OPEN") or "POSITION_OPEN"),
                total_equity=total_account_equity,
                current_qty=qty,
                is_etf=is_etf,
                is_top_confirmed=(f_confirmed and f_sc >= 70.0 and t_sc >= 70.0),
                is_suspended=is_suspended,
                data_validity_flag=data_validity_flag
            )

            raw_buy_watch = pos_risk["raw_buy_watch"]
            rebound_delta = pos_risk["buy_rebound_delta"]
            raw_initial_stop = pos_risk["raw_initial_stop"]
            candidate_stop = pos_risk["candidate_stop"]
            ratchet_stop = pos_risk["ratchet_stop"]
            kiwoom_stop_tick = pos_risk["kiwoom_stop_tick"]
            is_stop_breached = pos_risk.get("is_stop_breached", False) or (prev_confirmed_stop > 0 and current_price <= prev_confirmed_stop)
            raw_profit_activation = pos_risk["raw_profit_activation"]
            effective_profit_activation = raw_profit_activation
            profit_act_status = pos_risk["profit_activation_status"]
            profit_trail_delta = pos_risk["profit_trail_delta"]
            profit_trail = pos_risk["profit_trail"]
            kiwoom_target_tick = pos_risk["kiwoom_target_tick"]
            effective_exit_line = pos_risk["effective_exit_line"]
            kiwoom_exit_tick = pos_risk["kiwoom_exit_tick"]
            slippage_buffer = pos_risk["slippage_buffer"]
            risk_per_share = pos_risk["risk_per_share"]
            account_risk_pct = pos_risk["account_risk_pct"]
            risk_budget_amount = pos_risk["risk_budget_amount"]
            risk_target_qty = pos_risk["risk_target_qty"]
            weight_cap_qty = pos_risk["weight_cap_qty"]
            final_risk_target_qty = pos_risk["final_risk_target_qty"]
            excess_qty = pos_risk["excess_qty"]
            weight_excess_qty = pos_risk["weight_excess_qty"]
            entry_stage = pos_risk["entry_stage"]
            lifecycle_status = pos_risk["lifecycle_status"]
            profit_progress_1atr_reached = bool(highest_close >= (p0 + a0))

            # 동일 포지션 사이클 내 손절 래칫 / 익절 추적선 절대 하향 금지 Fail-Closed 검증
            if not is_migrated_anchor and prev_confirmed_stop > 0:
                if isinstance(kiwoom_stop_tick, (int, float)) and kiwoom_stop_tick < prev_confirmed_stop:
                    err_ratchet = f"🛑 [손절 래칫 하향 감지 - 발송 차단] {name}({code}) 금일 확정 손절가({kiwoom_stop_tick}) < 전일 확정 손절가({prev_confirmed_stop})"
                    logger.critical(err_ratchet)
                    raise RuntimeError(err_ratchet)

            if profit_act_status == "ACTIVE":
                prev_pt = safe_float(p_row.get("profit_trail"))
                if prev_pt > 0 and profit_trail < prev_pt:
                    err_trail = f"🛑 [익절 추적선 하향 감지 - 발송 차단] {name}({code}) 금일 추적선({profit_trail}) < 전일 추적선({prev_pt})"
                    logger.critical(err_trail)
                    raise RuntimeError(err_trail)

            # 스마트폰 조치 및 손절 갱신 상태 판정
            if is_suspended or trade_mode == "SUSPENDED_HOLD":
                smartphone_action = "HOLD — 주문 설정 금지"
                stop_update_status = "HOLD (거래정지)"
            elif p_row.get("user_override_flag") or trade_mode == "USER_OVERRIDE":
                smartphone_action = "수동감시 — 자동 변경 금지"
                stop_update_status = "수동감시"
            elif data_validity_flag == 0 or trade_mode == "HOLD":
                smartphone_action = "HOLD — 주문 설정 금지"
                stop_update_status = "HOLD (데이터보류)"
            elif is_stop_breached:
                smartphone_action = "손절선 침범 — 즉시 확인"
                stop_update_status = "🚨 손절선 침범 — 즉시 확인"
            elif prev_confirmed_stop == 0 or is_migrated_anchor:
                smartphone_action = "신규 입력"
                stop_update_status = "🆕 신규설정"
            elif isinstance(kiwoom_stop_tick, (int, float)) and kiwoom_stop_tick > prev_confirmed_stop:
                smartphone_action = "상향 수정"
                stop_update_status = "⬆️ 상향수정"
            else:
                smartphone_action = "변경 없음"
                stop_update_status = "유지"

            # 권고 방향 및 실제 권고 주문수량 산출
            user_override_flag = False
            manual_order_info = ""
            if code == "234920" or trade_mode == "SUSPENDED_HOLD":
                order_direction = "보류 (거래정지 [매매불가])"
                actual_recommended_qty = 0
            elif data_validity_flag == 0 or trade_mode == "HOLD":
                order_direction = f"보류 ({' / '.join(data_hold_reasons) if data_hold_reasons else 'DATA_HOLD'})"
                actual_recommended_qty = 0
            elif trade_mode == "CONCENTRATION_RISK":
                if weight_excess_qty > 0:
                    reduce_qty = max(1, math.floor(weight_excess_qty * 0.33)) # 20% 초과분의 33% 3분할 축소
                    order_direction = "매도 (20% 초과분할축소 33%)"
                    actual_recommended_qty = reduce_qty
                else:
                    order_direction = "보유 (비중 20% 이내 유지)"
                    actual_recommended_qty = 0
            elif trade_mode == "RECOVERY":
                order_direction = "매도 (손실축소 30%)"
                actual_recommended_qty = max(1, math.floor(qty * 0.30))
            elif trade_mode == "EMERGENCY":
                order_direction = "매도 (긴급축소 50%)"
                actual_recommended_qty = max(1, math.floor(qty * 0.50))
            elif trade_mode == "NORMAL" and tech_eval.get("signal_type") == "1차 신규매수":
                order_direction = "매수 (분할진입 50%)"
                actual_recommended_qty = max(1, math.floor(final_risk_target_qty * 0.5))
            else:
                order_direction = "보유 (관망/홀딩)"
                actual_recommended_qty = 0

            # 10. 호가 보정값 및 HOLD / USER_OVERRIDE 처리
            kiwoom_buy_tick = adjust_krx_tick_size(raw_buy_watch, "down", is_etf=is_etf) if raw_buy_watch > 0 else 0

            if code == "234920" or trade_mode == "SUSPENDED_HOLD":
                display_stop_tick = "HOLD"
                display_target_tick = "HOLD"
                display_buy_tick = "HOLD"
                display_exit_tick = "HOLD"
                auto_order_enabled = False
            elif data_validity_flag == 0 or trade_mode == "HOLD":
                display_stop_tick = "HOLD"
                display_target_tick = "HOLD"
                display_buy_tick = "HOLD"
                display_exit_tick = "HOLD"
                auto_order_enabled = False
            else:
                display_stop_tick = kiwoom_stop_tick
                display_target_tick = kiwoom_target_tick
                display_buy_tick = kiwoom_buy_tick
                display_exit_tick = kiwoom_exit_tick
                auto_order_enabled = True

            # 11. 30분봉 수급 지표 수집
            try:
                from src.analysis.intraday_analysis import Intraday30mAnalyzer
                intra_analyzer = Intraday30mAnalyzer()
                intra_res = intra_analyzer.analyze_30m_indicators(code)
            except Exception as e_intra:
                logger.error(f"30분봉 지표 수집 실패 ({code}): {e_intra}")
                intra_res = {
                    "adx_14_30m": 0.0, "plus_di_30m": 0.0, "minus_di_30m": 0.0,
                    "obv_30m": 0, "obv_30m_trend": "미수집", "chaikin_osc_30m": 0,
                    "chaikin_flow_30m": "미수집", "signal_30m_text": "대기",
                    "intraday_cho_recent2": [0, 0], "intraday_cho_is_subzero_2bars": False,
                    "intraday_cho_note": "", "is_30m_breakdown": False,
                    "is_obv_dead": False, "is_cho_outflow": False, "is_30m_bearish_2plus": False
                }

            # 12. DB 업데이트 (V4 30개 필드 영속 저장)
            db_stop_tick = safe_float(kiwoom_stop_tick, 0.0)
            db_ratchet_stop = safe_float(ratchet_stop, 0.0)
            db_act_raw = safe_float(raw_profit_activation, 0.0)
            db_act_eff = safe_float(effective_profit_activation, 0.0)
            db_trail_price = safe_float(profit_trail, 0.0)
            db_exit_line = safe_float(effective_exit_line, 0.0)
            prev_profit_trail_val = safe_float(p_row.get("profit_trail"), 0.0)

            self.db.execute_non_query("""
                UPDATE portfolio_positions SET
                    position_cycle_id = ?, parameter_version = ?, trade_mode = ?, mode_override = ?,
                    entry_stage = ?, lifecycle_status = ?,
                    anchor_price_p0 = ?, anchor_atr_a0 = ?, anchor_created_at = ?, atr_method = ?, atr_timeframe = ?,
                    current_completed_atr = ?, natr_pct = ?, initial_stop = ?, profit_progress_1atr_reached = ?,
                    highest_close = ?, highest_intraday = ?, previous_confirmed_stop = ?, ratchet_stop = ?,
                    profit_activation_raw = ?, profit_activation_effective = ?, profit_activation_status = ?,
                    highest_after_activation = ?, previous_profit_trail = ?, profit_trail = ?, effective_exit_line = ?,
                    account_risk_pct = ?, risk_budget_amount = ?, risk_per_share = ?, recommended_quantity = ?,
                    slippage_buffer = ?, data_validity_flag = ?, data_hold_reason = ?,
                    highest_close_price = ?, confirmed_stop_price = ?, updated_at = CURRENT_TIMESTAMP
                WHERE stock_code = ?
            """, (
                cycle_id, ATR_ENGINE_VERSION, trade_mode, mode_override,
                entry_stage, lifecycle_status,
                p0, a0, anchor_created_at, self.config["atr_method"], self.config["atr_timeframe"],
                at, natr_pct, raw_initial_stop, (1 if profit_progress_1atr_reached else 0),
                highest_close, highest_intraday, db_stop_tick, db_ratchet_stop,
                db_act_raw, db_act_eff, profit_act_status,
                highest_intraday, prev_profit_trail_val, db_trail_price, db_exit_line,
                account_risk_pct, risk_budget_amount, risk_per_share, actual_recommended_qty,
                slippage_buffer, data_validity_flag, " / ".join(data_hold_reasons) if data_hold_reasons else "정상",
                highest_close, db_stop_tick, code
            ))

            eval_list.append({
                "stock_code": code,
                "stock_name": name,
                "quantity": qty,
                "avg_buy_price": int(avg_p),
                "current_price": current_price,
                "daily_change_pct": analysis.get("daily_change_pct", 0.0) if analysis else 0.0,
                "high_low_swing_pct": analysis.get("high_low_swing_pct", 0.0) if analysis else 0.0,
                "total_invested": int(total_inv),
                "eval_amount": int(eval_amount),
                "eval_weight_pct": 0.0,
                "pnl_amount": int(pnl_amount),
                "pnl_pct": pnl_pct,

                # V4 파라미터 및 앵커
                "parameter_version": ATR_ENGINE_VERSION,
                "trade_mode": trade_mode,
                "entry_stage": entry_stage,
                "lifecycle_status": lifecycle_status,
                "position_cycle_id": cycle_id,
                "anchor_price_p0": int(round(p0)),
                "anchor_atr_a0": round(a0, 1),
                "current_completed_atr": round(at, 1),
                "natr_pct": natr_pct,
                "atr_14": round(at, 1),
                "atr_pct": natr_pct,
                "atr_round": atr_bundle.get("atr_round"),
                "atr_text": atr_bundle.get("atr_text"),
                "buy_trailing_dist": atr_bundle.get("buy_trailing_dist"),
                "sell_trailing_dist": atr_bundle.get("sell_trailing_dist"),
                "atr_detail_text": atr_bundle.get("atr_detail_text"),
                "atr_base_date": atr_bundle.get("atr_base_date"),
                "is_migrated_anchor": is_migrated_anchor,

                # V4 매매가격선
                "buy_watch_price": int(round(raw_buy_watch)),
                "buy_rebound_delta": rebound_delta,
                "initial_stop_price": int(round(raw_initial_stop)),
                "highest_close_price": int(round(highest_close)),
                "profit_progress_1atr_reached": bool(profit_progress_1atr_reached),
                "prev_confirmed_stop": int(round(prev_confirmed_stop)),
                "ratchet_stop_price": int(round(ratchet_stop)),
                "confirmed_stop_price": kiwoom_stop_tick,
                "stop_update_status": stop_update_status,

                # 익절 및 트레일링선
                "raw_profit_activation": int(round(raw_profit_activation)),
                "profit_activation_price": int(round(raw_profit_activation)),
                "profit_activation_raw": int(round(raw_profit_activation)),
                "profit_activation_effective": int(round(effective_profit_activation)),
                "profit_activation_status": profit_act_status,
                "profit_trail_delta": profit_trail_delta,
                "profit_trail": int(round(profit_trail)),
                "profit_trail_price": int(round(profit_trail)),
                "effective_exit_line": int(round(effective_exit_line)),
                "target_profit_price": kiwoom_target_tick,
                "smartphone_action": smartphone_action,
                "is_stop_breached": is_stop_breached,

                # 키움 호가 보정값
                "kiwoom_buy_tick_price": display_buy_tick,
                "kiwoom_stop_tick_price": display_stop_tick,
                "kiwoom_target_tick_price": display_target_tick,
                "kiwoom_exit_tick_price": kiwoom_exit_tick if auto_order_enabled else "HOLD",

                # 포지션 사이징 및 5단계 세부 수량
                "slippage_buffer": int(round(slippage_buffer)),
                "risk_per_share": int(round(risk_per_share)),
                "account_risk_pct": account_risk_pct * 100.0,
                "risk_budget_amount": int(round(risk_budget_amount)),
                "risk_based_qty": risk_target_qty,
                "weight_cap_qty": weight_cap_qty,
                "risk_target_qty": final_risk_target_qty,
                "excess_qty": excess_qty,
                "weight_excess_qty": weight_excess_qty,
                "user_override_flag": user_override_flag,
                "manual_order_info": manual_order_info,
                "order_direction": order_direction,
                "recommended_quantity": actual_recommended_qty,
                "recommended_order_qty": actual_recommended_qty,
                "data_validity_flag": data_validity_flag,
                "data_hold_reason": " / ".join(data_hold_reasons) if data_hold_reasons else "정상",
                "auto_order_enabled": auto_order_enabled,

                # 전략 검증 메타데이터 (포지션 변경 후 유효성 검증 결과)
                "strategy_status": val_map.get(code, {}).get("strategy_status", "NORMAL"),
                "strategy_warning": val_map.get(code, {}).get("strategy_warning", ""),
                "strategy_revalidation_required": val_map.get(code, {}).get("strategy_revalidation_required", False),
                "revalidation_reasons": val_map.get(code, {}).get("revalidation_reasons", []),
                "stop_status": val_map.get(code, {}).get("stop_status", "ACTIVE"),
                "target1_status": val_map.get(code, {}).get("target1_status", "NONE"),
                "target2_status": val_map.get(code, {}).get("target2_status", "NONE"),

                # 점수 및 수급
                "f_score": f_sc,
                "t_score": t_sc,
                "final_score": final_sc,
                "growth_pts": analysis.get("growth_pts", 0.0) if analysis else 0.0,
                "cf_pts": analysis.get("cf_pts", 0.0) if analysis else 0.0,
                "cat_pts": analysis.get("cat_pts", 0.0) if analysis else 0.0,
                "stab_pts": analysis.get("stab_pts", 0.0) if analysis else 0.0,
                "val_pts": analysis.get("val_pts", 0.0) if analysis else 0.0,
                "data_completeness": completeness,
                "is_etf": is_etf,
                "f_score_confirmed": f_confirmed,

                # Verified completed-bar provenance; never use execution time.
                "completed_30m_timestamp": intra_res.get("completed_30m_timestamp"),
                "intraday_last_timestamp": intra_res.get("intraday_last_timestamp", "N/A"),
                "intraday_data_quality": intra_res.get("intraday_quality", "UNKNOWN"),
                # 30분봉 상세
                "obv_dead_date": tech_eval.get("obv_dead_date", "N/A"),
                "obv_dead_elapsed_days": tech_eval.get("obv_dead_elapsed_days", 0),
                "daily_cho_recent2": tech_eval.get("daily_cho_recent2", [0, 0]),
                "daily_cho_is_subzero_2bars": tech_eval.get("daily_cho_is_subzero_2bars", False),
                "adx_di_dominance": tech_eval.get("adx_di_dominance", "-"),
                "is_minus_di_dominant": tech_eval.get("is_minus_di_dominant", False),
                "is_tier3_sell_a": tech_eval.get("is_tier3_sell_a", False),
                "is_tier3_sell_b": tech_eval.get("is_tier3_sell_b", False),
                "is_tier3_sell": tech_eval.get("is_tier3_sell", False),
                "adx_14_30m": intra_res.get("adx_14_30m", 0.0),
                "plus_di_30m": intra_res.get("plus_di_30m", 0.0),
                "minus_di_30m": intra_res.get("minus_di_30m", 0.0),
                "obv_30m": intra_res.get("obv_30m", 0),
                "obv_30m_trend": intra_res.get("obv_30m_trend", "미수집"),
                "chaikin_osc_30m": intra_res.get("chaikin_osc_30m", 0),
                "chaikin_flow_30m": intra_res.get("chaikin_flow_30m", "미수집"),
                "intraday_cho_recent2": intra_res.get("intraday_cho_recent2", [0, 0]),
                "intraday_cho_is_subzero_2bars": intra_res.get("intraday_cho_is_subzero_2bars", False),
                "intraday_cho_note": intra_res.get("intraday_cho_note", ""),
                "is_30m_breakdown": intra_res.get("is_30m_breakdown", False),
                "is_obv_dead": intra_res.get("is_obv_dead", False),
                "is_cho_outflow": intra_res.get("is_cho_outflow", False),
                "is_30m_bearish_2plus": intra_res.get("is_30m_bearish_2plus", False),
                "signal_30m_text": intra_res.get("signal_30m_text", "대기"),
                "action_status": "안정 보유 (홀딩)",
                "reason": analysis.get("reason", "분석 데이터 정상") if analysis else "데이터 부족"
            })

        # 계좌 비중(%) 산출 및 원시 비중 무결성 검증 (99.9% ~ 100.1%)
        if eval_list:
            raw_weights = [(item["eval_amount"] / total_account_equity) * 100.0 for item in eval_list]
            raw_weight_sum = sum(raw_weights)

            for item, raw_w in zip(eval_list, raw_weights):
                item["eval_weight_pct"] = round(raw_w, 1)

            display_weight_sum = round(sum(item["eval_weight_pct"] for item in eval_list), 1)
            logger.info(f"[PortfolioManager] 전체 보유종목 계좌 원시 비중 합계 검증: {raw_weight_sum:.4f}% (표시 합계: {display_weight_sum}%, 기준: 99.9% ~ 100.1%)")

            if not (99.9 <= raw_weight_sum <= 100.1):
                logger.critical(
                    f"[PortfolioManager] 🛑 [계좌비중 무결성 오류] 보유종목 원시 비중 합계({raw_weight_sum:.4f}%)가 정상 허용 범위(99.9% ~ 100.1%)를 벗어났습니다. "
                    f"분자와 분모 가격 불일치 또는 비중 산식 왜곡으로 판단하여 메일 발송을 차단합니다."
                )
                raise RuntimeError(f"계좌 비중 합계({raw_weight_sum:.4f}%) 무결성 검증 실패 (99.9% ~ 100.1% 범위 이탈)")

        # 순위 4원화 (확정 순위 / 잠정 순위 / ETF 순위 / 거래정지 제외)
        suspended_stocks = [x for x in eval_list if x.get("trade_mode") == "SUSPENDED_HOLD" or x.get("stock_code") == "234920"]
        confirmed_stocks = [x for x in eval_list if not x["is_etf"] and x["f_score_confirmed"] and x not in suspended_stocks]
        unconfirmed_stocks = [x for x in eval_list if not x["is_etf"] and not x["f_score_confirmed"] and x not in suspended_stocks]
        etf_stocks = [x for x in eval_list if x["is_etf"]]

        confirmed_stocks.sort(key=lambda x: x["final_score"], reverse=True)
        unconfirmed_stocks.sort(key=lambda x: x["final_score"], reverse=True)
        etf_stocks.sort(key=lambda x: x["t_score"], reverse=True)

        for rank_idx, item in enumerate(confirmed_stocks, 1):
            item["rank"] = f"확정 {rank_idx}위"

        for rank_idx, item in enumerate(unconfirmed_stocks, 1):
            item["rank"] = f"잠정 {rank_idx}위"

        for rank_idx, item in enumerate(etf_stocks, 1):
            item["rank"] = f"ETF {rank_idx}위"

        for item in suspended_stocks:
            item["rank"] = "순위제외 (거래정지)"
            item["t_score"] = 0.0
            item["final_score"] = 0.0
            item["data_completeness"] = 50.0

        # 매매 대응전략 5단계 복합 판정
        for item in eval_list:
            weight_pct = item["eval_weight_pct"]
            f_confirmed = item["f_score_confirmed"]
            completeness = item["data_completeness"]
            rank = item.get("rank", "순위")
            trade_mode = item.get("trade_mode", "NORMAL")

            is_tier3_sell = item.get("is_tier3_sell", False)
            is_minus_di_dominant = item.get("is_minus_di_dominant", False)
            adx_note = " (ADX -DI우세 확인)" if is_minus_di_dominant else " (ADX 방향 불일치, 참고)"
            intraday_cho_note = item.get("intraday_cho_note", "")
            is_30m_bearish_2plus = item.get("is_30m_bearish_2plus", False)
            is_30m_breakdown = item.get("is_30m_breakdown", False)
            is_cho_outflow = item.get("is_cho_outflow", False)
            is_stop_breached_item = item.get("is_stop_breached", False)

            if trade_mode == "SUSPENDED_HOLD" or item.get("stock_code") == "234920":
                item["action_status"] = "⚠️ 거래정지 [상장적격성 실질심사 (매매불가)]"
                item["order_direction"] = "보류 (거래정지 [매매불가])"
                item["recommended_order_qty"] = 0
                item["recommended_quantity"] = 0
            elif item.get("user_override_flag", False):
                item["action_status"] = "⚠️ 사용자 수동감시"
            elif is_stop_breached_item:
                item["action_status"] = "🚨 손절선 침범 [손실축소 판단 필요]"
            elif trade_mode == "HOLD" or not f_confirmed or completeness < 90.0:
                item["action_status"] = f"⚠️ {item['data_hold_reason']} (보류)"
            elif trade_mode == "EMERGENCY":
                item["action_status"] = "🚨 반등 시 긴급 비중축소"
            elif trade_mode == "RECOVERY":
                item["action_status"] = "🔄 반등 시 손실축소 분할매도"
            elif trade_mode == "CONCENTRATION_RISK" and item.get("weight_excess_qty", 0) > 0:
                item["action_status"] = f"⚠️ 비중과다({weight_pct}%) [초과 {item['weight_excess_qty']:,}주 분할축소]"
            elif weight_pct > self.config["max_position_weight_pct"]:
                if is_tier3_sell:
                    item["action_status"] = f"⚠️ 비중과다({weight_pct}%) + 🚨 매도조건 충족 (추매금지/보유)"
                elif is_30m_breakdown:
                    item["action_status"] = f"⚠️ 비중과다({weight_pct}%) + 🚨 30m 이중수급이탈 (추매금지/보유)"
                elif is_cho_outflow:
                    item["action_status"] = f"⚠️ 비중과다({weight_pct}%) + ⚠️ 30m CHO유출 (추매금지/보유)"
                else:
                    item["action_status"] = f"⚠️ 비중과다({weight_pct}%) 집중위험 (추매금지/보유)"
            elif is_tier3_sell:
                item["action_status"] = f"🚨 매도 대응{adx_note}{intraday_cho_note}"
            elif (
                str(item.get("order_direction", "")).startswith("매수")
                and item.get("recommended_order_qty", 0) >= 1
                and item.get("data_validity_flag", 1) == 1
                and item.get("auto_order_enabled", True)
                and trade_mode == "NORMAL"
                and is_30m_bearish_2plus
                and item["t_score"] >= 50.0
            ):
                item["action_status"] = "🎯 30m 눌림목 분할매수"
            else:
                item["action_status"] = "🟢 계속 보유/홀딩"

        # 최신 산출된 ATR 메타데이터를 reconciler 및 스냅샷/시트에 갱신 (비동기 안전 호출)
        try:
            from src.engine.portfolio_reconciler import PortfolioReconciler
            atr_map = {
                item["stock_code"]: {
                    "atr_14": item.get("current_completed_atr") if (item.get("current_completed_atr") or 0) > 0 else item.get("atr_round"),
                    "base_date": item.get("atr_base_date"),
                }
                for item in eval_list
            }
            reconciler = PortfolioReconciler()
            reconciler.reconcile(
                [
                    {
                        "stock_code": it["stock_code"],
                        "quantity": it["quantity"],
                        "avg_buy_price": it["avg_buy_price"],
                        "current_price": it["current_price"],
                        "stock_name": it["stock_name"],
                    }
                    for it in eval_list
                ],
                atr_map=atr_map,
                sync_to_sheet=True
            )
        except Exception as e_reconcile:
            logger.debug(f"[PortfolioManager] get_held_portfolio_status 후 ATR 시트 갱신 건너뜀: {e_reconcile}")

        return eval_list
