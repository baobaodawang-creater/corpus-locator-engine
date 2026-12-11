# Commentary on the search notes / 检索笔记评注

The LIKE fallback reads every chunk, so on a large library a two-character query is slower than a trigram query. In practice this is acceptable because short queries are rare and the scan stays inside one library.

逐行扫描会读遍每个片段，所以在大库里两个字的查询比三元组查询慢。实际使用中可以接受：短查询不多，而且扫描只在一座库之内进行。
