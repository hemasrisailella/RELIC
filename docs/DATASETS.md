# Datasets

The workload runs against 10 datasets and 17 target string columns.

| Dataset | SQL Server database | Target table.column | Rows | Index | Source |
|---|---|---|--:|:-:|---|
| TPC-H | `tpch_10gb` | `customer.c_phone`, `part.p_name`, `orders.o_comment`, `lineitem.l_comment` | 1.5M / 2.0M / 15.0M / 60.0M | yes | TPC-H `dbgen`, scale factor 10 (https://www.tpc.org/tpch/) |
| TPC-DS | `tpc_ds_10gb` | `item.i_item_desc`, `item.i_product_name`, `customer.c_last_name`, `customer.c_email_address` | 102K / 102K / 500K / 500K | yes | TPC-DS `dsdgen`, scale factor 10 (https://www.tpc.org/tpcds/) |
| DSB | `dsb_10gb` | `item.i_item_desc` | 102K | yes | DSB generator, scale factor 10 (Ding et al., PVLDB 2021) |
| DBLP | `dblp` | `dblp_large.title` | 1.61M | yes | DBLP publication records (AMiner/ArnetMiner citation data, Tang et al., KDD 2008) |
| Enron | `enron` | `emails.subject` | 517K | yes | Enron e-mail corpus, CMU release (https://www.cs.cmu.edu/~enron) |
| IMDB (JOB) | `imdb` | `title_basics.primarytitle`, `name_basics.primaryname` | 12.7M / 15.5M | yes | IMDb non-commercial datasets `title.basics` / `name.basics` (https://datasets.imdbws.com); JOB's own `imdb.tgz` is no longer served, and these files carry the same text columns |
| US-Accidents | `us_acc` | `us_accidents.description` | 7.73M | yes | US-Accidents (Moosavi et al., SIGSPATIAL 2019; Kaggle) |
| BIRD | `bird` | `bird_text.content` | 98K | no | BIRD text-to-SQL benchmark, dev set: the natural-language text columns of its 11 SQLite databases pooled into one table (Li et al., NeurIPS 2023) |
| PROSITE | `prosite` | `protein_seq.sequence` | 100K | no | protein sequences; the workload's PROSITE signatures come from PROSITE (Sigrist et al., Nucleic Acids Research 2012) |
| Webpages | `webpages` | `pages.content` | 53K | no | Common Crawl, Winter 2013 crawl (CC-MAIN-2013-48), WET files (HTML stripped) |
