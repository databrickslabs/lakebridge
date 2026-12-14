-- 9 - Chart: cpu_consumption_by_hour_and_query_type
with query_metrics as (select user_id
                               ,query_id 
                               ,duration/1000.0 as run_time_ms
                           from sys_query_detail
                          where step_id = -1
                            and start_time > '2000-01-01'
                            and end_time > '2000-01-01')
      ,query_overview as (select * from query_view natural join query_metrics)
select 'chart_cpu_consumption_by_hour_and_query_type' set_name
      ,query_type
      ,sum(run_time_ms)::double precision as sum_cpu_time
      ,date_part(hour,start_time)::int as hour
  from query_overview
 where run_time_ms > 0
 group by 1,2,4
;
