"""
Train and evaluate the breakout-prediction model.

Trains two models on breakout_features.csv:
  1. Logistic regression baseline (median-imputed features, since
     LogisticRegression can't handle NaN natively)
  2. LightGBM (native NaN handling -- no imputation, per the EDA decision
     to keep all rows/features rather than dropping to the ~271 complete
     rows)

Split is BY DATE, not random -- earlier as_of_dates train, most recent
as_of_dates test. This matters because multiple rows come from the same
track's trajectory; a random split would let the model see a track's
later behavior during training and "cheat" on an earlier test row from
the same track.

Usage:
    python train_breakout_model.py
"""

import pandas as pd
import numpy as np
import joblib
from sklearn.linear_model import LogisticRegression
from sklearn.impute import SimpleImputer
from sklearn.metrics import classification_report, roc_auc_score, precision_score, recall_score
import lightgbm as lgb

FEATURE_COLS = [
    "current_rank", "velocity_1d", "velocity_3d", "velocity_7d",
    "acceleration", "volatility_14d", "days_tracked_so_far", "n_sources_today",
]
TEST_FRACTION = 0.25  # most recent 25% of DATES (not rows) become the test set
MODEL_PATH = "breakout_model.joblib"
OUTSIDE_TOP_N = 20  # train/evaluate only on rows STARTING outside this rank -- see load_labeled_data


def load_labeled_data(path="breakout_features.csv"):
    df = pd.read_csv(path, parse_dates=["as_of_date"])
    df = df.dropna(subset=["label"])
    # LABEL FIX: the label is "reaches rank <= 20 within 5 days". For a track
    # already in the top 20 that is trivially true, so including those rows
    # inflated AUC (the model just learned "low current_rank => 1"). The
    # dashboard only surfaces tracks OUTSIDE the top 20, so the model must be
    # trained and scored on exactly that population: rows that START outside it.
    n_before = len(df)
    df = df[df["current_rank"] > OUTSIDE_TOP_N]
    print(f"Kept {len(df)} of {n_before} labeled rows starting outside the top {OUTSIDE_TOP_N}")
    return df.reset_index(drop=True)


def split_by_date(df, test_fraction=TEST_FRACTION):
    """Split by as_of_date, not by row -- all rows from the same date
    land on the same side of the split, and no test date precedes any
    train date."""
    dates = sorted(df["as_of_date"].unique())
    cutoff_idx = int(len(dates) * (1 - test_fraction))
    cutoff_date = dates[cutoff_idx]

    train = df[df["as_of_date"] < cutoff_date]
    test = df[df["as_of_date"] >= cutoff_date]
    return train, test, cutoff_date


def evaluate(name, y_true, y_pred, y_proba):
    print(f"\n=== {name} ===")
    print(classification_report(y_true, y_pred, target_names=["no breakout", "breakout"]))
    try:
        auc = roc_auc_score(y_true, y_proba)
        print(f"ROC-AUC: {auc:.3f}")
    except ValueError:
        print("ROC-AUC: undefined (test set has only one class present)")


METRICS_LOG = "model_metrics.csv"


def log_metrics(model_name, y_true, y_pred, y_proba, n_train, n_test, cutoff_date):
    """Append one row of test-set scores to model_metrics.csv so the
    model's performance can be tracked week over week."""
    import csv, os
    from datetime import date
    auc = roc_auc_score(y_true, y_proba) if len(set(y_true)) > 1 else ""
    row = {
        "run_date": date.today().isoformat(),
        "model": model_name,
        "train_rows": n_train,
        "test_rows": n_test,
        "test_start_date": cutoff_date.date(),
        "test_positives": int(y_true.sum()),
        "roc_auc": round(auc, 4) if auc != "" else "",
        "precision": round(precision_score(y_true, y_pred, zero_division=0), 4),
        "recall": round(recall_score(y_true, y_pred, zero_division=0), 4),
    }
    new_file = not os.path.exists(METRICS_LOG)
    with open(METRICS_LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new_file:
            w.writeheader()
        w.writerow(row)


def main():
    df = load_labeled_data()
    train, test, cutoff_date = split_by_date(df)

    print(f"Total labeled rows: {len(df)}")
    print(f"Train: {len(train)} rows (dates before {cutoff_date.date()})")
    print(f"Test:  {len(test)} rows (dates from {cutoff_date.date()} onward)")

    if len(test) == 0 or len(train) == 0:
        print("\nNot enough date range to split -- need more accumulated days before "
              "a real train/test split is meaningful.")
        return

    X_train, y_train = train[FEATURE_COLS], train["label"]
    X_test, y_test = test[FEATURE_COLS], test["label"]

    # --- Baseline: logistic regression (needs imputed features) ---
    imputer = SimpleImputer(strategy="median")
    X_train_imputed = imputer.fit_transform(X_train)
    X_test_imputed = imputer.transform(X_test)

    logreg = LogisticRegression(max_iter=1000)
    logreg.fit(X_train_imputed, y_train)
    logreg_pred = logreg.predict(X_test_imputed)
    logreg_proba = logreg.predict_proba(X_test_imputed)[:, 1]
    evaluate("Logistic Regression (baseline, median-imputed)", y_test, logreg_pred, logreg_proba)
    log_metrics("logistic_regression", y_test, logreg_pred, logreg_proba, len(train), len(test), cutoff_date)

    # --- Real model: LightGBM (native NaN handling, no imputation) ---
    lgbm = lgb.LGBMClassifier(random_state=42, verbose=-1)
    lgbm.fit(X_train, y_train)
    lgbm_pred = lgbm.predict(X_test)
    lgbm_proba = lgbm.predict_proba(X_test)[:, 1]
    evaluate("LightGBM (native NaN handling)", y_test, lgbm_pred, lgbm_proba)
    log_metrics("lightgbm", y_test, lgbm_pred, lgbm_proba, len(train), len(test), cutoff_date)

    # --- Feature importance ---
    print("\n=== LightGBM feature importance ===")
    importance = pd.Series(lgbm.feature_importances_, index=FEATURE_COLS).sort_values(ascending=False)
    print(importance.to_string())
    print("\nNote: current_rank is still expected to matter (rank 25 is closer to the "
          "top 20 than rank 48), but it is no longer a trivial leak now that rows "
          "already inside the top 20 are excluded.")
    print(f"Base rate of breakout in test set: {y_test.mean():.3f}")

    # --- Save a FINAL production model, refit on ALL labeled data ---
    # The date-split model above exists purely to give an honest, unbiased
    # evaluation (it never saw its own test dates during training). This
    # final model is a separate fit -- same hyperparameters, but trained on
    # every labeled row available, since a deployed model shouldn't throw
    # away the most recent (and most relevant) dates just because they were
    # held out for evaluation. Its own performance is not separately
    # re-measured here; the numbers above are the honest estimate of how
    # well this approach generalizes.
    X_all, y_all = df[FEATURE_COLS], df["label"]
    final_model = lgb.LGBMClassifier(random_state=42, verbose=-1)
    final_model.fit(X_all, y_all)

    joblib.dump({"model": final_model, "feature_cols": FEATURE_COLS}, MODEL_PATH)
    print(f"\nSaved final production model (trained on all {len(df)} labeled rows) to {MODEL_PATH}")


if __name__ == "__main__":
    main()
