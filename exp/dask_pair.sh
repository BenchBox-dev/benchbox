set -euo pipefail
label=$1
files=(benchbox/core/tpcdi/dataframe/family/{context,runner}.py benchbox/platforms/dataframe/{dask_df,expression_family,pandas_family_etl}.py)
if [[ $label = B* ]]; then
    for file in "${files[@]}"; do cp "../$file" "$file"; done
    expected='ee97926d3f7cb28a7ade947edaf066495d4faa91 87fbac27fa8c5fc1001190e2f58fd7d975240001 7e703d5cd453a2f1557f7a213b4fc9b540ff26b3 1ec4b56b4dea9156094292f57e172c86b679cb98 1f1e161036748c9a105a97d85af9afb5ae8c8be0'
    actual=$(git hash-object "${files[@]}" | paste -sd' ' -)
    echo "6b8f47578e sources $actual"
    test "$actual" = "$expected"
else
    git archive HEAD "${files[@]}" | tar -x
fi
bash exp/ab.sh dask-df "$label" verify
