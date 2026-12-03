import threading
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, case, extract, func
from sqlalchemy.orm import Session
from datetime import datetime

from app.core.database import SessionLocal, get_db
from app.models.ModelMetric import Modelmetrics
from app.models.Product import Products
from app.models.Sales import Sales_data
from app.models.Prediction import Predictions 
from app.schemas.Prediction import PredictionProduct, PredictionRequest, PredictionResponse
from app.dependencies.authorization import get_current_user

from ml.feature_engineering import (
    FEATURES,
    handle_negative_sales,
    fix_period_bug,
    aggregate_monthly,
    fill_monthly_gaps,
    add_lag_and_moving_average,
    handle_missing_values,
    forecast_month,
)

router = APIRouter(prefix="/predict", tags=["Prediksi"])

NOTEBOOKS_DIR = Path(__file__).resolve().parents[2] / "ml"/ "notebooks"
TRAINED_MODELS = NOTEBOOKS_DIR / "trained_models"
GENERAL_SCOPE = "ALL"
MIN_HISTORY_MONTHS = 6 #jagaan minimal 6 bulan histori produknya

ALGO_NAME_TO_KEY = {
    "Random Forest Regression": "random_forest",
    "Extra Trees Regression": "extra_trees",
    "Gradient Boosting Regression": "gradient_boosting",
    "random_forest": "random_forest",
    "extra_trees": "extra_trees",
    "gradient_boosting": "gradient_boosting",
}

_router_cache: dict[str, dict] = {}
# Lock supaya file router (.joblib, ukurannya besar) hanya dimuat sekali walau banyak request paralel
_router_lock = threading.Lock()
# Penanda backfill riwayat prediksi yang berjalan di background
_backfill_lock = threading.Lock()
_backfill_running = False

# fungsi buat dapetin nama algonya
def get_algo_key(algorithm_name: str) -> str:
    if algorithm_name in ALGO_NAME_TO_KEY:
        return ALGO_NAME_TO_KEY[algorithm_name]
    return algorithm_name.lower().replace(" regression", "").replace(" ", "_")

# fungsi dapetin modelnya yang udh kelatih
def get_router_bundle(algorithm_name: str) -> dict:
    algo_key = get_algo_key(algorithm_name)
    if algo_key in _router_cache:
        return _router_cache[algo_key]
    with _router_lock:
        if algo_key not in _router_cache:
            path = TRAINED_MODELS / f"{algo_key}_router.joblib"
            if not path.exists():
                raise HTTPException(
                    status_code=503,
                    detail=f"File model router '{path.name}' belum tersedia di {TRAINED_MODELS}. Silakan retrain terlebih dahulu.",
                )
            _router_cache[algo_key] = joblib.load(path)
    return _router_cache[algo_key]

# fungsi biar encoder baru ketulis kebaca kalo engga misal ada produk baru ikut retrain dia dianggep ga dikenal
def clear_encoder_cache():
    _router_cache.clear()

# fungsi buat cek apakah produk udh pernah ikut train
def is_product_known(bundle: dict, product_code: str) -> bool:
    if product_code in bundle.get("products", {}):
        return True
    fallback_all = bundle.get("fallback_all")
    if fallback_all and "encoders" in fallback_all:
        enc = fallback_all["encoders"]
        if isinstance(enc, dict) and "produk" in enc and hasattr(enc["produk"], "classes_"):
            return product_code in enc["produk"].classes_
    return True

# fungsi buat modelnya nentuin nih tpi dibelakang layar 
def resolve_model_for_product(bundle: dict, product: Products):
    products_dict = bundle.get("products", {})
    lob_dict = bundle.get("fallback_lob", {})
    fallback_all = bundle.get("fallback_all")

    if product.product_code in products_dict:
        return products_dict[product.product_code]["model"], f"Per-Produk ({product.product_code})"
    elif product.lob in lob_dict:
        return lob_dict[product.lob]["model"], f"Fallback LOB ({product.lob})"
    elif fallback_all is not None:
        return fallback_all["model"], "Fallback ALL (Model Umum)"

    raise HTTPException(
        status_code=503,
        detail=f"Tidak ditemukan model (Per-Produk, LOB, maupun ALL) untuk produk '{product.product_code}'.",
    )

# Data dari DB berupa objek date Python (dtype object), sedangkan feature engineering
# memakai accessor .dt yang butuh datetime64 (seperti hasil baca Excel di notebook).
# Konversi di sini supaya feature_engineering.py tidak perlu diubah.
def to_datetime_period(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["PERIOD_MO"] = pd.to_datetime(df["PERIOD_MO"])
    return df

def get_active_general_model(db: Session) -> Modelmetrics:
    active_general = (
        db.query(Modelmetrics)
        .filter(Modelmetrics.is_active == True)
        .first()
    )
    if active_general:
        return active_general

    fallback_model = (
        db.query(Modelmetrics)
        .order_by(Modelmetrics.metric_id.desc())
        .first()
    )
    if fallback_model:
        return fallback_model

    raise HTTPException(
        status_code=503,
        detail="Belum ada model yang aktif. silakan retrain & pilih model utama terlebih dahulu",
    )

def get_sales_history(db: Session, product_code: str) -> tuple[pd.DataFrame, Products]:
    product = db.query(Products).filter(Products.product_code == product_code).first()
    if product is None:
        raise HTTPException(status_code=404, detail=f"Produk '{product_code}' tidak ditemukan")
    rows = (
        db.query(Sales_data)
        .filter(Sales_data.product_id == product.product_id)
        .order_by(Sales_data.transaction_date)
        .all()
    )

    if not rows:
        raise HTTPException(status_code=404, detail=f"Produk '{product_code}' belum memiliki data penjualan")

    df = pd.DataFrame([{
        "KODE_PRODUK": product.product_code,
        "LOB": product.lob,
        "LEAD_TIME": product.lead_time,
        "PERIOD_MO": r.transaction_date,
        "SALES_QTY": r.quantity_sold,
    } for r in rows])
    return df, product

def generate_forecasts_for_all_products(
    db: Session,
    active_model: Modelmetrics,
    horizon: int = 6,
):
    print(f"\n[Forecast] Memulai generate forecast {horizon} bulan untuk model: {active_model.algorithm_name}...")
    bundle = get_router_bundle(active_model.algorithm_name)

    # 1. Ambil semua produk & seluruh sales_data sekaligus (Hanya 2 Query SQL, bukan ribuan!)
    products = db.query(Products).order_by(Products.product_code.asc()).all()
    all_sales = (
        db.query(Sales_data.product_id, Sales_data.transaction_date, Sales_data.quantity_sold)
        .order_by(Sales_data.transaction_date.asc())
        .all()
    )

    # Kelompokkan sales berdasarkan product_id di memori
    sales_by_product: dict[int, list] = {}
    for prod_id, trans_date, qty in all_sales:
        sales_by_product.setdefault(prod_id, []).append((trans_date, qty))

    # 2. Ambil semua prediksi existing sekaligus agar bisa di-upsert (baik historis maupun masa depan)
    existing_preds = db.query(Predictions).all()
    existing_map = {
        (p.product_id, p.prediction_period.date() if hasattr(p.prediction_period, "date") else p.prediction_period): p
        for p in existing_preds
    }

    generated = 0
    skipped = []
    now = datetime.now()

    for idx, product in enumerate(products, start=1):
        if not is_product_known(bundle, product.product_code):
            skipped.append(product.product_code)
            continue

        prod_sales = sales_by_product.get(product.product_id)
        if not prod_sales:
            skipped.append(product.product_code)
            continue

        df_hist = pd.DataFrame([
            {
                "KODE_PRODUK": product.product_code,
                "LOB": product.lob,
                "LEAD_TIME": product.lead_time,
                "PERIOD_MO": trans_date,
                "SALES_QTY": qty,
            }
            for trans_date, qty in prod_sales
        ])

        df_hist = to_datetime_period(df_hist)
        df_hist = handle_negative_sales(df_hist, verbose=False)
        df_hist = fix_period_bug(df_hist)
        df_hist = aggregate_monthly(df_hist, verbose=False)
        df_hist = fill_monthly_gaps(df_hist, verbose=False)
        df_hist = df_hist.sort_values("PERIOD_MO").reset_index(drop=True)

        if len(df_hist) < MIN_HISTORY_MONTHS:
            skipped.append(product.product_code)
            continue

        model_produk, _ = resolve_model_for_product(bundle, product)

        # set n jobs = 1
        if hasattr(model_produk, "n_jobs"):
            model_produk.n_jobs = 1

        # A. Simpan prediksi historis pada seluruh periode yang sudah punya data aktual (untuk halaman Riwayat Prediksi)
        df_feat = add_lag_and_moving_average(df_hist.copy())
        df_feat = handle_missing_values(df_feat, verbose=False)
        if not df_feat.empty:
            hist_preds = np.maximum(0.0, model_produk.predict(df_feat[FEATURES]))
            for period_val, sales_val, pred_val in zip(
                df_feat["PERIOD_MO"].tolist(),
                df_feat["SALES_QTY"].tolist(),
                hist_preds.tolist(),
            ):
                hist_period_dt = pd.Timestamp(period_val).to_pydatetime()
                hist_key = (product.product_id, hist_period_dt.date())
                actual_val = float(sales_val)
                rounded_pred = round(float(pred_val), 2)

                if hist_key in existing_map:
                    existing_obj = existing_map[hist_key]
                    existing_obj.metric_id = active_model.metric_id
                    existing_obj.predicted_quantity = rounded_pred
                    existing_obj.actual_quantity = actual_val
                    existing_obj.created_at = now
                else:
                    new_hist_pred = Predictions(
                        product_id=product.product_id,
                        metric_id=active_model.metric_id,
                        prediction_period=hist_period_dt,
                        predicted_quantity=rounded_pred,
                        actual_quantity=actual_val,
                        created_at=now,
                    )
                    db.add(new_hist_pred)
                    existing_map[hist_key] = new_hist_pred

        # B. Simpan prediksi 6 bulan ke depan dimulai dari bulan berjalan
        history_values = df_hist["SALES_QTY"].tolist()
        last_period = pd.Timestamp(year=datetime.now().year, month=datetime.now().month, day=1) - pd.DateOffset(months=1)

        try:
            forecast = forecast_month(
                model_produk,
                history_values,
                last_period,
                horizon=horizon,
            )
        except Exception as e:
            print(f"[ERROR Forecast] Gagal pada produk {product.product_code}: {repr(e)}")
            raise

        for item in forecast:
            prediction_period = pd.Timestamp(
                year=int(item["tahun"]),
                month=int(item["bulan"]),
                day=1,
            ).to_pydatetime()

            key = (product.product_id, prediction_period.date())
            if key in existing_map:
                existing_obj = existing_map[key]
                existing_obj.metric_id = active_model.metric_id
                existing_obj.predicted_quantity = float(item["predicted_quantity"])
                existing_obj.created_at = now
            else:
                new_pred = Predictions(
                    product_id=product.product_id,
                    metric_id=active_model.metric_id,
                    prediction_period=prediction_period,
                    predicted_quantity=float(item["predicted_quantity"]),
                    actual_quantity=None,
                    created_at=now,
                )
                db.add(new_pred)
                existing_map[key] = new_pred

        generated += 1

        # Commit bertahap dan tampilkan log progres setiap 200 produk
        if idx % 200 == 0 or idx == len(products):
            db.commit()
            print(f"  -> [Forecast] Progres: {idx}/{len(products)} produk ({generated} berhasil dibuat)...")

    db.commit()
    print(f"[Forecast] Selesai! Total {generated} produk berhasil diprediksi, {len(skipped)} dilewati.\n")

    return {
        "products_forecasted": generated,
        "products_skipped": skipped,
    }

def _run_history_backfill():
    # Jalan di thread terpisah dengan session DB sendiri (tidak memakai koneksi milik request)
    global _backfill_running
    db = SessionLocal()
    try:
        active_model = get_active_general_model(db)
        generate_forecasts_for_all_products(db=db, active_model=active_model, horizon=6)
    except Exception as e:
        db.rollback()
        print(f"[History Backfill] Gagal melakukan backfill prediksi historis: {repr(e)}")
    finally:
        db.close()
        with _backfill_lock:
            _backfill_running = False


def start_history_backfill() -> bool:
    # Mulai backfill sekali saja; request berikutnya tidak memicu proses dobel
    global _backfill_running
    with _backfill_lock:
        if _backfill_running:
            return False
        _backfill_running = True
    threading.Thread(target=_run_history_backfill, daemon=True).start()
    return True


@router.get("/products", response_model=list[PredictionProduct])
def get_prediction_products(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    return db.query(Products).order_by(Products.product_code.asc()).all()


@router.post("", response_model=PredictionResponse)
def predict_sales(
    payload: PredictionRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    df_hist, product = get_sales_history(db, payload.product_code)
    active_model = get_active_general_model(db)
    product_id = product.product_id
    product_code = product.product_code
    metric_id = active_model.metric_id
    algorithm_name = active_model.algorithm_name

    # Lepas koneksi DB ke pool selama proses load model & prediksi (bisa lama),
    # supaya request paralel lain tidak kehabisan koneksi (QueuePool limit).
    # expunge dulu agar atribut product/model tidak memicu query ulang setelah commit.
    db.expunge(product)
    db.expunge(active_model)
    db.commit()

    # Load bundle router milik algoritma yang sedang aktif
    bundle = get_router_bundle(algorithm_name)
 
    if not is_product_known(bundle, payload.product_code):
        raise HTTPException(
            status_code=422,
            detail=(
                f"Produk '{payload.product_code}' belum dikenali oleh sistem model "
                f"(produk baru / belum ikut proses retrain terakhir)."
            ),
        )
 
    df_hist = to_datetime_period(df_hist)
    df_hist = handle_negative_sales(df_hist, verbose=False)
    df_hist = fix_period_bug(df_hist)
    df_hist = aggregate_monthly(df_hist, verbose=False)
    df_hist = fill_monthly_gaps(df_hist, verbose=False)
    df_hist = df_hist.sort_values("PERIOD_MO").reset_index(drop=True)
 
    if len(df_hist) < MIN_HISTORY_MONTHS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Histori penjualan produk '{payload.product_code}' belum cukup "
                f"(minimal {MIN_HISTORY_MONTHS} bulan kalender, baru ada {len(df_hist)})."
            ),
        )
 
    # Auto-routing ke model spesifik milik produk ini (atau fallback jika < 10 baris)
    model_produk, scope_label = resolve_model_for_product(bundle, product)
 
    history_values = df_hist["SALES_QTY"].tolist()
    # Paksa titik awal forecast dihitung dari bulan saat ini (Oktober 2026) 
    last_period = pd.Timestamp(year=datetime.now().year, month=datetime.now().month, day=1) - pd.DateOffset(months=1)

    forecast = forecast_month(
        model_produk,
        history_values,
        last_period,
        horizon=payload.horizon,
    )

    now = datetime.now()
    periods = [
        pd.Timestamp(year=int(item["tahun"]), month=int(item["bulan"]), day=1).to_pydatetime()
        for item in forecast
    ]

    # Ambil semua prediksi existing untuk produk + periode ini dalam 1 query (belum punya aktual),
    # supaya halaman forecasting yang dibuka berkali-kali tidak bikin data dobel
    existing_rows = (
        db.query(Predictions)
        .filter(
            Predictions.product_id == product_id,
            Predictions.prediction_period.in_(periods),
            Predictions.actual_quantity.is_(None),
        )
        .order_by(Predictions.prediction_id.desc())
        .all()
    )
    existing_map: dict = {}
    for row in existing_rows:
        key = row.prediction_period.date() if hasattr(row.prediction_period, "date") else row.prediction_period
        existing_map.setdefault(key, row)

    for item, prediction_period in zip(forecast, periods):
        existing = existing_map.get(prediction_period.date())
        if existing:
            existing.metric_id = metric_id
            existing.predicted_quantity = float(item["predicted_quantity"])
            existing.created_at = now
        else:
            db.add(Predictions(
                product_id=product_id,
                metric_id=metric_id,
                prediction_period=prediction_period,
                predicted_quantity=float(item["predicted_quantity"]),
                actual_quantity=None,
                created_at=now,
            ))

    db.commit()

    return PredictionResponse(
        product_code=product_code,
        algorithm_used=f"{algorithm_name} ({scope_label})",
        forecast=forecast,
    )

# fungsi buat history forecast
@router.get("/history")
def get_prediction_history(
    year: int | None = Query(default=None),
    product_code: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # Dukungan format tanggal ganda di sales_data:
    # - Konvensi dataset (YYYY-01-MM, bulan di bagian day saat month == 1 dan day 1..12)
    # - Format tanggal standar (YYYY-MM-DD, bulan di bagian month)
    sales_year = extract("year", Sales_data.transaction_date)
    raw_month = extract("month", Sales_data.transaction_date)
    raw_day = extract("day", Sales_data.transaction_date)
    sales_month = case(
        (and_(raw_month == 1, raw_day.between(1, 12)), raw_day),
        else_=raw_month,
    )

    # Total penjualan aktual per produk per bulan
    actual_subq = (
        db.query(
            Sales_data.product_id.label("product_id"),
            sales_year.label("yr"),
            sales_month.label("mo"),
            func.sum(Sales_data.quantity_sold).label("actual_qty"),
        )
        .filter(
            Sales_data.transaction_date.isnot(None),
            Sales_data.quantity_sold.isnot(None),
        )
        .group_by(Sales_data.product_id, sales_year, sales_month)
        .subquery()
    )

    pred_year = extract("year", Predictions.prediction_period)
    pred_month = extract("month", Predictions.prediction_period)

    def _build_base_query(require_actual: bool = True):
        latest_pred_ids = (
            db.query(func.max(Predictions.prediction_id))
            .group_by(Predictions.product_id, Predictions.prediction_period)
        )
        q = (
            db.query(
                Predictions,
                Products.product_code,
                actual_subq.c.actual_qty,
            )
            .join(Products, Predictions.product_id == Products.product_id)
        )
        join_cond = and_(
            actual_subq.c.product_id == Predictions.product_id,
            actual_subq.c.yr == pred_year,
            actual_subq.c.mo == pred_month,
        )
        if require_actual:
            q = q.join(actual_subq, join_cond)
        else:
            q = q.outerjoin(actual_subq, join_cond)

        return q.filter(Predictions.prediction_id.in_(latest_pred_ids))

    base_query = _build_base_query(require_actual=True)

    # Jika tabel predictions belum memiliki baris pada periode historis yang ada di sales_data
    # (karena sebelumnya hanya men-generate periode masa depan), jalankan backfill di background
    # dengan session sendiri, supaya request ini tidak menahan koneksi DB terlalu lama.
    backfill_started = False
    if base_query.limit(1).count() == 0:
        has_sales = db.query(Sales_data.product_id).limit(1).first() is not None
        if has_sales:
            backfill_started = start_history_backfill()
        # Fallback ke seluruh data prediksi di DB jika baris historis sedang di-backfill
        base_query = _build_base_query(require_actual=False)
    else:
        # Jika data prediksi historis sebelumnya hanya tersimpan sebagian (tail 6 bulan)
        # sehingga tahun awal di sales_data belum ter-cover, jalankan backfill penuh sekali.
        min_sales_yr = db.query(func.min(sales_year)).scalar()
        min_pred_yr = base_query.with_entities(func.min(pred_year)).scalar()
        if (
            min_sales_yr is not None
            and min_pred_yr is not None
            and int(min_pred_yr) > int(min_sales_yr) + 1
        ):
            backfill_started = start_history_backfill()

    # Daftar produk untuk dropdown filter
    products_list = [
        {
            "product_code": p.product_code,
            "product_name": p.product_name,
            "lob": p.lob,
        }
        for p in db.query(Products).order_by(Products.product_code.asc()).all()
    ]

    # Filter berdasarkan kode produk jika dipilih oleh pengguna
    product_filtered_query = base_query
    if product_code:
        product_filtered_query = product_filtered_query.filter(
            Products.product_code == product_code
        )
        # Jika produk tertentu belum punya baris yang match aktual tapi punya prediksi di tabel predictions
        if product_filtered_query.limit(1).count() == 0:
            product_filtered_query = _build_base_query(require_actual=False).filter(
                Products.product_code == product_code
            )

    # Daftar tahun yang tersedia
    years = [
        int(result[0])
        for result in (
            product_filtered_query.with_entities(pred_year)
            .distinct()
            .order_by(pred_year.desc())
            .all()
        )
        if result[0] is not None
    ]

    query = product_filtered_query
    if year is not None:
        query = query.filter(pred_year == year)

    # Data grafik diurutkan secara kronologis (Tahun ASC, Bulan ASC)
    chart_agg = (
        query.with_entities(
            pred_year.label("yr"),
            pred_month.label("mo"),
            func.sum(Predictions.predicted_quantity).label("pred_qty"),
            func.sum(actual_subq.c.actual_qty).label("act_qty"),
            func.count(actual_subq.c.actual_qty).label("act_count"),
        )
        .group_by(pred_year, pred_month)
        .order_by(pred_year.asc(), pred_month.asc())
        .all()
    )

    chart_data = []
    for yr, mo, pred_qty, act_qty, act_count in chart_agg:
        if yr is None or mo is None:
            continue
        yr_int = int(yr)
        mo_int = int(mo)
        chart_data.append({
            "prediction_period": f"{yr_int:04d}-{mo_int:02d}-01",
            "year": yr_int,
            "month": mo_int,
            "predicted_quantity": float(pred_qty or 0.0),
            "actual_quantity": float(act_qty) if (act_count and act_count > 0 and act_qty is not None) else None,
        })

    total = query.count()

    # Urutkan data secara kronologis (prediction_period ASC)
    rows = (
        query.order_by(
            Predictions.prediction_period.asc(),
            Products.product_code.asc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    data = []
    for prediction, prod_code, actual_qty in rows:
        predicted = float(prediction.predicted_quantity)
        actual_val = actual_qty if actual_qty is not None else prediction.actual_quantity
        actual = float(actual_val) if actual_val is not None else None
        error = (actual - predicted) if actual is not None else None

        if actual is None:
            status = "Pending"
        elif actual == 0:
            status = "Highly Accurate" if round(predicted) == 0 else "Over-predicted"
        else:
            error_percentage = abs(error) / abs(actual) * 100
            if error_percentage <= 10:
                status = "Highly Accurate"
            elif predicted < actual:
                status = "Under-predicted"
            else:
                status = "Over-predicted"

        data.append({
            "prediction_id": prediction.prediction_id,
            "prediction_period": prediction.prediction_period,
            "product_code": prod_code,
            "predicted_quantity": predicted,
            "actual_quantity": actual,
            "error": error,
            "status": status,
        })

    total_pages = (total + limit - 1) // limit if total > 0 else 0

    return {
        "data": data,
        "chart_data": chart_data,
        "products": products_list,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
        "years": years,
        # True jika riwayat sedang disiapkan di background (refresh halaman beberapa saat lagi)
        "backfill_running": backfill_started or _backfill_running,
    }
