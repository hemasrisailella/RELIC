"""The classification metrics score_qwen.py reports (taken verbatim from the working tree's train_gbt_v3.py)."""
from sklearn.metrics import (accuracy_score, precision_score, recall_score, f1_score,
                             matthews_corrcoef, roc_auc_score, average_precision_score, confusion_matrix)


def metrics(yt, yp, pr):
    tn, fp, fn, tp = confusion_matrix(yt, yp, labels=[0, 1]).ravel()
    return dict(n=int(len(yt)), acc=accuracy_score(yt, yp),
                prec=precision_score(yt, yp, zero_division=0),
                rec=recall_score(yt, yp, zero_division=0),
                f1=f1_score(yt, yp, zero_division=0),
                mcc=matthews_corrcoef(yt, yp),
                auc=(roc_auc_score(yt, pr) if len(set(yt)) > 1 else float("nan")),
                tn=int(tn), fp=int(fp), fn=int(fn), tp=int(tp))
