cd ~/data/traffic_data && for p in road gravel walk; do
  rsync -avzP traffic_dump_$p.csv charm@88.99.161.250:~/disk/traffic_dumps/traffic_final_$p.csv || break
done